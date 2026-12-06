#!/usr/bin/env python3
"""Run the default IGVC mission and score one autonomous lap."""

import argparse
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time
from xml.etree import ElementTree as ET

from ament_index_python.packages import get_package_share_directory
import cv2
from lifecycle_msgs.srv import GetState
from nav_msgs.msg import Odometry
import numpy as np
import rclpy
from rclpy.executors import ExternalShutdownException
from rcl_interfaces.msg import Log
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import Image, PointCloud2
import yaml


class Course:
    def __init__(self, share):
        world = ET.parse(share / 'worlds/igvc_course.sdf').find('world')
        include = world.find("include[uri='model://orange_igvc']")
        dx, dy, *_ = map(float, include.findtext('pose').split())
        model_dir = share / 'models/orange_igvc'
        model = ET.parse(model_dir / 'model.sdf').find('model')
        size = model.findtext("link[@name='ground']/visual/geometry/plane/size")
        width, height = map(float, size.split())
        texture = cv2.imread(str(model_dir / 'materials/textures/ground.png'))
        if texture is None:
            raise ValueError('Cannot read the course ground texture')
        # Reject isolated bright flecks in the asphalt texture.
        white = (texture.min(axis=2) >= 235).astype(np.uint8)
        _, labels, stats, _ = cv2.connectedComponentsWithStats(white, connectivity=8)
        self.paint = (stats[:, cv2.CC_STAT_AREA][labels] >= 25) & (labels != 0)
        rows, cols = self.paint.shape
        self.x = dx + ((np.arange(cols) + 0.5) / cols - 0.5) * width
        self.y = dy + (0.5 - (np.arange(rows) + 0.5) / rows) * height
        self.pixel_margin = math.hypot(width / cols, height / rows) / 2

        self.barrels = []
        for link in model.findall('link'):
            if link.get('name').startswith('construction_barrel'):
                x, y, *_ = map(float, link.findtext('pose').split())
                self.barrels.append((x + dx, y + dy))
        self.barrels = np.asarray(self.barrels)
        if not len(self.barrels) or not self.paint.any():
            raise ValueError('Course has no barrels or detectable lane paint')
        mesh = ET.parse(model_dir / 'meshes/construction_barrel.dae')
        unit = float(mesh.find('.//{*}unit').get('meter'))
        vertices = mesh.find(".//{*}vertices/{*}input[@semantic='POSITION']")
        source = mesh.find(f".//{{*}}source[@id='{vertices.get('source')[1:]}']")
        positions = np.fromstring(source.findtext('{*}float_array'), sep=' ').reshape(-1, 3)
        self.barrel_radius = float(np.max(np.hypot(positions[:, 0], positions[:, 1]))) * unit

        nav_file = share / 'config/igvc/nav2_params_igvc_autonav.yaml'
        with nav_file.open() as stream:
            params = yaml.safe_load(stream)['local_costmap']['local_costmap']['ros__parameters']
        self.footprint = np.asarray(yaml.safe_load(params['footprint']))
        self.lower = self.footprint.min(axis=0)
        self.upper = self.footprint.max(axis=0)
        self.reach = np.max(np.linalg.norm(self.footprint, axis=1)) + self.pixel_margin
        if set(map(tuple, self.footprint)) != {
            (x, y) for x in (self.lower[0], self.upper[0])
            for y in (self.lower[1], self.upper[1])
        }:
            raise ValueError('Lap scoring expects a rectangular Nav2 footprint')

    def measure(self, x, y, yaw):
        c, s = math.cos(yaw), math.sin(yaw)
        delta = self.barrels - (x, y)
        local = delta @ np.array([[c, -s], [s, c]])
        gap = np.linalg.norm(local - np.clip(local, self.lower, self.upper), axis=1)
        clearance = max(0.0, float(gap.min()) - self.barrel_radius)

        cols = np.flatnonzero(np.abs(self.x - x) <= self.reach)
        rows = np.flatnonzero(np.abs(self.y - y) <= self.reach)
        rr, cc = np.nonzero(self.paint[np.ix_(rows, cols)])
        px, py = self.x[cols[cc]] - x, self.y[rows[rr]] - y
        lx, ly = c * px + s * py, -s * px + c * py
        lo, hi = self.lower - self.pixel_margin, self.upper + self.pixel_margin
        on_line = bool(np.any((lo[0] <= lx) & (lx <= hi[0]) &
                              (lo[1] <= ly) & (ly <= hi[1])))
        return on_line, clearance


class LapScore(Node):
    def __init__(self, course, total):
        super().__init__('track3_lap_score')
        self.course, self.total = course, total
        self.stamp = None
        self.last_pose_wall = None
        self.last_goal_wall = None
        self.started = self.ended = None
        self.sent = set()
        self.reached = set()
        self.skipped = set()
        self.clearance = None
        self.crossings = 0
        self.last_touch = None
        self.gates = 0
        self.motion_reference = None
        self.last_motion_stamp = None
        self.error = None
        self.sensors = set()
        self.sensor_subs = {
            topic: self.create_subscription(
                msg_type, topic, lambda _msg, name=topic: self.sensors.add(name),
                qos_profile_sensor_data)
            for topic, msg_type in (
                ('/odometry/global', Odometry), ('/velodyne_points', PointCloud2),
                *[(f'/zed_{cam}/zed_node/rgb/color/rect/image', Image)
                  for cam in ('front', 'left', 'right')])
        }
        self.create_subscription(Odometry, '/track3/rover_pose', self.on_pose, 10)
        self.create_subscription(Log, '/rosout', self.on_log, 100)

    def on_log(self, msg):
        if msg.name != 'mission_manager' or self.ended is not None:
            return
        if match := re.match(r'Sending wp(\d+) -> NavigateToPose', msg.msg):
            index = int(match[1])
            self.sent.add(index)
            self.last_goal_wall = time.monotonic()
            print(f'Heading to checkpoint {index + 1}/{self.total}', flush=True)
            if index == 0 and self.started is None:
                self.started = self.stamp
        elif match := re.match(r'wp(\d+) (?:reached \(dist=|result: SUCCEEDED$)', msg.msg):
            self.reached.add(int(match[1]))
        elif match := re.match(r'wp(\d+) did not complete .*skip-on-failure', msg.msg):
            self.skipped.add(int(match[1]))
        elif match := re.match(r'wp(\d+) REJECTED', msg.msg):
            self.error = f'Nav2 rejected checkpoint {int(match[1]) + 1}'
        elif 'waypoints reached' in msg.msg and 'mission complete' in msg.msg:
            # The mission manager says "complete" even when it skips a waypoint.
            self.ended = self.stamp

    def on_pose(self, msg):
        self.last_pose_wall = time.monotonic()
        stamp = msg.header.stamp
        self.stamp = stamp.sec + stamp.nanosec / 1e9
        if self.started is None or self.ended is not None:
            return
        p, q = msg.pose.pose.position, msg.pose.pose.orientation
        if self.motion_reference is None or math.dist(self.motion_reference, (p.x, p.y)) >= 0.5:
            self.motion_reference = (p.x, p.y)
            self.last_motion_stamp = self.stamp
        yaw = math.atan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.y**2 + q.z**2))
        touch, clearance = self.course.measure(p.x, p.y, yaw)
        self.clearance = clearance if self.clearance is None else min(self.clearance, clearance)
        if touch:
            if self.last_touch is None or self.stamp - self.last_touch > 0.15:
                self.crossings += 1
            self.last_touch = self.stamp

        # The default route goes east, north, west and ends on the south lane.
        passed = (p.x >= 12, p.y >= 25, p.x <= -12, p.y <= 3)
        if self.gates < len(passed) and passed[self.gates]:
            self.gates += 1

    def report(self, status, reason):
        reached = (self.reached & self.sent) - self.skipped
        end = self.ended if self.ended is not None else self.stamp
        return {
            'status': status,
            'reason': reason,
            'checkpoints_hit': len(reached),
            'checkpoints_total': self.total,
            'missed_checkpoints': [i + 1 for i in range(self.total) if i not in reached],
            'lane_crossings': self.crossings if self.clearance is not None else None,
            'closest_barrel_clearance_m': self.clearance,
            'lap_time_sim_s': round(end - self.started, 3) if self.started is not None else None,
        }


def stop(processes):
    for proc in reversed(processes):
        try:
            os.killpg(proc.pid, signal.SIGINT)
        except ProcessLookupError:
            continue
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()


def spin_until(score, ready, timeout, processes):
    deadline = time.monotonic() + timeout
    while not ready():
        if any(proc.poll() is not None for proc in processes) or time.monotonic() >= deadline:
            return False
        rclpy.spin_once(score, timeout_sec=0.1)
    return True


def run(score, args, output, env, processes, share):
    def launch(label, *command):
        print(f'Starting {label}...', flush=True)
        with (output / f'{label}.log').open('w') as log:
            proc = subprocess.Popen(
                ['ros2', *command],
                env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        processes.append(proc)

    launch('sim', 'launch', 'avl_description', 'sim.launch.py', 'headless:=true', 'score_lap:=true')
    if not spin_until(score,
                      lambda: score.stamp is not None and score.sensors == score.sensor_subs.keys(),
                      args.startup_timeout, processes):
        missing = sorted(score.sensor_subs.keys() - score.sensors)
        if score.stamp is None:
            missing.append('/track3/rover_pose')
        return 'failed', 'Simulator did not bring up ' + ', '.join(missing) + '. See sim.log.'

    for sub in score.sensor_subs.values():
        score.destroy_subscription(sub)
    lifecycle = score.create_client(GetState, '/bt_navigator/get_state')
    launch('navigation', 'launch', 'avl_description', 'nav_sim.launch.py', 'mission:=false')
    if not spin_until(score, lifecycle.service_is_ready, args.startup_timeout, processes):
        return 'failed', 'Nav2 lifecycle service unavailable. See navigation.log.'
    active = False
    activation_deadline = time.monotonic() + args.startup_timeout
    while not active and time.monotonic() < activation_deadline:
        future = lifecycle.call_async(GetState.Request())
        if not spin_until(score, future.done, 5, processes):
            return 'failed', 'Nav2 lifecycle service did not respond. See navigation.log.'
        active = future.result().current_state.label == 'active'
        if not active:
            rclpy.spin_once(score, timeout_sec=0.25)
            time.sleep(0.25)
    if not active:
        return 'failed', 'Nav2 did not activate. See navigation.log.'

    launch('mission', 'run', 'avros_navigation', 'mission_manager', '--ros-args',
           '-p', f'waypoints_file:={share / "config/igvc/waypoints_lap.yaml"}',
           '-p', 'use_sim_time:=true')
    mission_launch = time.monotonic()
    deadline = mission_launch + args.wall_timeout
    while score.ended is None:
        rclpy.spin_once(score, timeout_sec=0.1)
        if score.error:
            return 'failed', score.error
        if any(proc.poll() is not None for proc in processes):
            return 'failed', 'A launch process exited. See the run logs.'
        now = time.monotonic()
        if now - score.last_pose_wall > args.startup_timeout:
            return 'failed', 'Lost Gazebo rover poses'
        if now - (score.last_goal_wall or mission_launch) > args.progress_timeout:
            return 'timeout', 'Mission stopped advancing through checkpoints. See mission.log.'
        if (score.last_motion_stamp is not None and
                score.stamp - score.last_motion_stamp >= args.stall_timeout):
            return 'incomplete', 'Rover stopped making physical progress. See mission.log.'
        if now >= deadline:
            return 'timeout', 'Wall clock limit reached before mission completion'

    final = score.total - 1
    if final not in score.reached or final in score.skipped or score.gates != 4:
        return 'incomplete', 'Mission ended without reaching the finish or passing all four course sections'
    return 'complete', None


def positive_seconds(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError('expected a positive number of seconds')
    return seconds


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--startup-timeout', type=positive_seconds, default=120)
    parser.add_argument('--progress-timeout', type=positive_seconds, default=180)
    parser.add_argument('--stall-timeout', type=positive_seconds, default=120)
    parser.add_argument('--wall-timeout', type=positive_seconds, default=2400)
    args = parser.parse_args()
    output = Path(tempfile.mkdtemp(prefix='marvin-lap-'))
    print(f'Saving score and logs to {output}', flush=True)

    # Keep the launch, bridge and score on one isolated local simulation.
    env = os.environ.copy()
    env.update(ROS_DOMAIN_ID=str(30 + os.getpid() % 70),
               ROS_LOCALHOST_ONLY='1', IGN_PARTITION=output.name,
               GZ_PARTITION=output.name, ROS_LOG_DIR=str(output / 'ros'))
    if 'WSL_DISTRO_NAME' in env:
        # Fortress's Ogre2 texture copies can fail on WSL's D3D12 backend.
        env.setdefault('LIBGL_ALWAYS_SOFTWARE', '1')
        env.setdefault('LP_NUM_THREADS', '8')
    os.environ.update(env)
    share = Path(get_package_share_directory('avl_description'))
    with (share / 'config/igvc/waypoints_lap.yaml').open() as stream:
        total = len(yaml.safe_load(stream)['waypoints'])

    rclpy.init(args=[])
    score = LapScore(Course(share), total)
    processes = []
    try:
        status, reason = run(score, args, output, env, processes, share)
    except (KeyboardInterrupt, ExternalShutdownException):
        status, reason = 'interrupted', 'Stopped by user'
    finally:
        stop(processes)
        score.destroy_node()
        rclpy.try_shutdown()

    report = score.report(status, reason)
    result = json.dumps(report, indent=2, allow_nan=False)
    (output / 'score.json').write_text(result + '\n', encoding='utf-8')
    print(result, flush=True)
    return 0 if status == 'complete' else 1


if __name__ == '__main__':
    raise SystemExit(main())
