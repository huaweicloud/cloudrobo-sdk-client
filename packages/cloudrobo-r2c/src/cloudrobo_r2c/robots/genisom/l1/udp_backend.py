"""Genisom high-level JSON/UDP transport. The child owns the socket and motion timer."""

import argparse
import ipaddress
import json
import math
import select
import signal
import socket
import sys
import time

from .backend import JOINT_NAMES

COMMANDS = {
    "emergency_stop": 0x5A,
    "stand_up": 0x7A,
    "sit_down": 0x6A,
    "move_mode": 0x8A,
    "balance_stand_mode": 0x9A,
    "lock_mode": 0x9B,
    "slow_speed": 0xAE,
    "normal_speed": 0xAF,
    "fast_speed": 0xB0,
    "jump": 1,
    "forward_jump": 2,
    "back_flip": 3,
    "greet": 4,
    "two_leg_stand": 5,
    "crawl_forward": 9,
    "climbing_high_platform": 10,
    "hand_stand": 11,
    "unload_squat": 12,
    "enter_lab_mode": 0xC1,
    "exit_lab_mode": 0xC2,
    "enter_entertainment_mode": 0xC3,
    "exit_entertainment_mode": 0xC4,
    "remote_control_right": 0xAA,
    "sdk_control_right": 0xB3,
    "roamerx_control_right": 0xB4,
    "general_sdk_control_right": 0xB5,
}
FUNCTIONS = {"remote": 1, "trace": 2, "sdk": 3, "general_sdk": 4, "roamer": 5}
POSTURES = {
    "stand_up": 1,
    "stand_down": 2,
    "lock": 3,
    "emergency": 4,
    "rl": 5,
    "stay": 6,
    "init": 7,
}
MOTIONS = {"running": 1, "rest": 2, "forbid": 3}
TRICKS = {
    "up_jump": 1,
    "front_jump": 2,
    "back_slip": 3,
    "greet": 4,
    "tow_leg_stand": 5,
    "forbid": 6,
    "unknown": 7,
    "unloading_squat": 8,
}
MODELS = {"XG": 0, "XGW": 1, "XGWHSPD": 2}
WHEEL_ONLY = {"crawl_forward", "climbing_high_platform", "hand_stand"}
LAB_ACTIONS = {"jump", "forward_jump", "back_flip", "greet", "two_leg_stand", "unload_squat"}
SPECIAL = LAB_ACTIONS | WHEEL_ONLY | {"enter_lab_mode", "enter_entertainment_mode"}
STANDING = {1, 5, 6}
HEARTBEAT_S = 0.05
FEEDBACK_MAX_AGE = 0.75


def vector(data, size):
    if (
        not isinstance(data, list)
        or len(data) != size
        or not all(type(x) in (int, float) and math.isfinite(x) for x in data)
    ):
        raise ValueError("invalid numeric vector")
    return data


def decode(packet):
    """Return a complete update for one telemetry type, or ignore an unrelated type."""
    kind = packet["type"]
    if kind == "feedback":
        return dict(
            function_mode=FUNCTIONS.get(packet["function"], 0),
            control_mode=POSTURES.get(packet["control_mode"], 0),
            motion_mode=MOTIONS.get(packet.get("motion_mode"), 0),
            motion_type=TRICKS.get(packet.get("motion_type"), 0),
        )
    if kind == "odom_info":
        return dict(
            body_velocity=vector(packet["v_body"], 3),
            world_velocity=vector(packet["v_world"], 3),
            position=vector(packet["position"], 3),
        )
    if kind == "leg_joint_info":
        joints = packet["leg_joint_info"]
        fields = {}
        for name, suffix in (
            ("joint_position", ""),
            ("joint_velocity", "_vel"),
            ("joint_torque", "_torque"),
        ):
            columns = [
                vector(joints["leg_" + joint + "_joint" + suffix], 4)
                for joint in ("abad", "hip", "knee")
            ]
            fields[name] = [value for leg in zip(*columns) for value in leg]
        return fields
    if kind == "imu_info":
        w, x, y, z = vector(packet["quat"], 4)
        return dict(
            quaternion_xyzw=[x, y, z, w],
            rpy=vector(packet["rpy"], 3),
            angular_velocity=vector(packet["gyro"], 3),
            linear_acceleration=vector(packet["acc"], 3),
        )
    if kind == "dog_state":
        return dict(model=MODELS.get(packet.get("model")), device_temperature_c=packet.get("temp"))
    if kind == "dev_info" and isinstance(packet.get("battery"), dict):
        battery = packet["battery"]
        return {
            "battery": {
                key: battery.get(wire)
                for key, wire in (
                    ("percentage", "power"),
                    ("voltage_v", "volt"),
                    ("current_a", "current"),
                    ("temperature_c", "temp"),
                    ("error_code", "error"),
                )
            }
        }
    if kind == "fault_info":
        return {"faults": packet.get("faults", [])}
    if kind == "speed_set":
        return {"speed_level": {"low": 1, "mid": 2, "high": 3}.get(packet.get("level"))}
    return {}


class DirectUDP:
    def __init__(self, sock, args):
        self.sock = sock
        self.target = (str(ipaddress.IPv4Address(args.host)), args.send_port)
        self.allow_motion = args.allow_motion
        self.allow_special = args.allow_special
        self.allow_full_input = args.allow_full_input
        self.state = {}
        self.seen = {}
        self.arm_requested = False
        self.arm_confirmed = False
        self.motion_deadline = 0.0

    def send(self, kind, **fields):
        data = json.dumps(
            dict(type=kind, role="sdk", **fields), allow_nan=False, separators=(",", ":")
        )
        self.sock.sendto(data.encode(), self.target)

    def neutral(self, *, force=False):
        if self.motion_deadline or force:
            self.send("remote", joystick=[0.0] * 4, button=[0] * 14)
            self.motion_deadline = 0.0
            return True
        return False

    def disarm(self, *, explicit=False):
        force_zero = explicit and self.arm_confirmed and self.state.get("control_mode") in STANDING
        self.arm_requested = False
        self.arm_confirmed = False
        return self.neutral(force=force_zero)

    def connected(self, now):
        return all(
            now - self.seen.get(kind, -math.inf) < FEEDBACK_MAX_AGE
            for kind in ("feedback", "leg_joint_info", "odom_info")
        )

    def tick(self, now):
        if not self.connected(now) or (self.arm_confirmed and self.state.get("function_mode") != 3):
            self.disarm()
        elif self.arm_requested:
            self.arm_confirmed = self.state.get("function_mode") == 3
        if self.motion_deadline and self.state.get("control_mode") not in STANDING:
            self.disarm()
        if self.motion_deadline and now >= self.motion_deadline:
            self.neutral()

    def receive(self):
        data, sender = self.sock.recvfrom(65535)
        received = time.monotonic()
        epoch_ms = time.time_ns() // 1_000_000
        if sender[0] != self.target[0]:
            return
        try:
            packet = json.loads(data)
            updates = decode(packet)
            if updates:
                json.dumps(updates, allow_nan=False)
                self.state.update(updates)
                kind = packet["type"]
                self.seen[kind] = received
                if kind in ("odom_info", "imu_info", "feedback"):
                    source = kind.removesuffix("_info")
                    self.state[source + "_rx_mono"] = received
                    self.state[source + "_rx_ms"] = epoch_ms
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            return

    def status(self, now):
        connected = self.connected(now)
        result = self.state.copy() if connected else {}
        return dict(
            result,
            connected=connected,
            joint_names=JOINT_NAMES if connected else [],
            mode=result.get("control_mode"),
            is_sdk_mode=connected and result.get("function_mode") == 3,
            allow_motion=self.allow_motion,
            allow_special=self.allow_special,
            allow_full_input=self.allow_full_input,
            arm_requested=self.arm_requested,
            motion_active=bool(self.motion_deadline),
        )

    def check_command(self, name):
        if name in SPECIAL and not self.allow_special:
            raise ValueError("special command disabled")
        model = self.state.get("model")
        if name in WHEEL_ONLY and model not in (1, 2):
            raise ValueError("wheel-only command")
        if name in LAB_ACTIONS:
            if model not in (0, 1, 2) or (name != "unload_squat" and model != 0):
                raise ValueError("unsupported model for special command")
            cancelling = (
                name == "two_leg_stand"
                and self.state.get("motion_type") == 5
                and self.state.get("motion_mode") == 1
            )
            if self.state.get("motion_mode") != 2 and not cancelling:
                raise ValueError("special command requires idle lab mode")

    def execute(self, request):
        now = time.monotonic()
        self.tick(now)
        op = request["op"]
        if op == "status":
            return self.status(now)
        if op == "stop":
            return {"command_issued": self.disarm(explicit=True)}
        if not self.allow_motion or not self.connected(now):
            raise ValueError("motion requires fresh feedback and explicit opt-in")
        if op == "arm":
            if not self.arm_requested and self.state["function_mode"] != 3:
                self.send("cmd", cmd=COMMANDS["sdk_control_right"])
            self.arm_requested = True
            self.arm_confirmed = self.state["function_mode"] == 3
        elif not self.arm_confirmed:
            raise ValueError("SDK control has not been confirmed")
        elif op == "oem_command":
            name = request["name"]
            self.check_command(name)
            self.neutral()
            self.send("cmd", cmd=COMMANDS[name])
            if name == "emergency_stop" or name.endswith("_control_right"):
                self.disarm()
        elif op in ("remote_input", "drive"):
            self.drive(op, request)
        else:
            raise ValueError("unknown UDP operation")
        return {"command_issued": True}

    def drive(self, op, request):
        if self.state["control_mode"] not in STANDING:
            raise ValueError("motion requires a standing posture")
        if op == "remote_input":
            if not self.allow_full_input:
                raise ValueError("full input disabled")
            axes = vector(request["axes"], 4)
            buttons = vector(request["buttons"], 14)
            if max(map(abs, axes)) > 1 or any(v not in (0, 1) for v in buttons):
                raise ValueError("invalid remote input")
        else:
            axes = vector([request["forward"], request["yaw"], request["lateral"], 0.0], 4)
            buttons = [0] * 14
            if max(map(abs, axes)) > 0.2:
                raise ValueError("drive input exceeds pulse limit")
        duration = request["duration_s"]
        if type(duration) not in (float, int) or not 0 < duration <= 0.4:
            raise ValueError("invalid motion duration")
        now = time.monotonic_ns()
        cutoff = request.get("deadline_monotonic_ns", now + 1_000_000_000)
        if type(cutoff) is not int or not now < cutoff <= now + 1_000_000_000:
            raise ValueError("motion deadline expired or invalid")
        deadline = min(cutoff, now + int(duration * 1e9)) / 1e9
        moving = any(axes) or any(buttons)
        if moving:
            self.motion_deadline = deadline
        # L1 v1.1.0 SetRemote arguments and on-wire joystick slots differ.
        forward, yaw, lateral, head = axes
        self.send("remote", joystick=[-yaw, -forward, -lateral, -head], button=buttons)
        if not moving:
            self.motion_deadline = 0.0

    def run(self):
        next_heartbeat = 0.0
        try:
            while True:
                now = time.monotonic()
                self.tick(now)
                if now >= next_heartbeat:
                    self.send("heartbeat")
                    next_heartbeat = now + HEARTBEAT_S
                wake = min(next_heartbeat, self.motion_deadline or next_heartbeat)
                ready, _, _ = select.select(
                    [self.sock, sys.stdin], [], [], max(0, wake - time.monotonic())
                )
                if self.sock in ready:
                    self.receive()
                if sys.stdin in ready:
                    line = sys.stdin.buffer.readline()
                    if not line:
                        return
                    req = json.loads(line)
                    try:
                        result = self.execute(req)
                        reply = dict(id=req["id"], ok=True, result=result)
                    except (KeyError, ValueError, TypeError) as exc:
                        reply = dict(id=req["id"], ok=False, error=str(exc))
                    print(json.dumps(reply, allow_nan=False), flush=True)
        finally:
            self.disarm()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", required=True)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--send-port", required=True, type=int)
    parser.add_argument("--recv-port", required=True, type=int)
    for option in ("motion", "special", "full-input"):
        parser.add_argument("--allow-" + option, action="store_true")
    args = parser.parse_args()

    def shutdown(_signum, _frame):
        raise SystemExit()

    signal.signal(signal.SIGTERM, shutdown)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((str(ipaddress.IPv4Address(args.bind)), args.recv_port))
        DirectUDP(sock, args).run()


if __name__ == "__main__":
    main()
