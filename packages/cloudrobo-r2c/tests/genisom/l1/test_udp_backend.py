"""Real UDP socket and R2C keyboard integration using a localhost-only L1 peer."""

import json
import os
import socket
import threading
import time
import unittest
from unittest.mock import patch

import yaml
from cloudrobo_r2c.robots.genisom.l1 import loopback_r2c as r2c
from cloudrobo_r2c.robots.genisom.l1.backend import NativeBackend
from cloudrobo_r2c.robots.genisom.l1.keyboard_r2c import KeyboardSession


class Peer:
    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.02)
        self.port = self.sock.getsockname()[1]
        self.frames = []
        self.function = "remote"
        self.mode = "init"
        self.feedback = True
        self.shutdown = threading.Event()
        self.thread = threading.Thread(target=self.run)

    def run(self):
        while not self.shutdown.is_set():
            try:
                raw, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            frame = json.loads(raw)
            self.frames.append(frame)
            if frame["role"] != "sdk":
                continue
            if frame["type"] == "cmd":
                cmd = frame["cmd"]
                if cmd == 0xB3:
                    self.function = "sdk"
                self.mode = {0x7A: "stand_up", 0x6A: "stand_down", 0x5A: "emergency"}.get(
                    cmd, self.mode
                )
            if frame["type"] == "heartbeat" and self.feedback:
                joints = {
                    f"leg_{joint}_joint{suffix}": [float(i)] * 4
                    for i, joint in enumerate(("abad", "hip", "knee"))
                    for suffix in ("", "_vel", "_torque")
                }
                for data in (
                    dict(type="feedback", function=self.function, control_mode=self.mode),
                    dict(type="odom_info", v_body=[0] * 3, v_world=[0] * 3, position=[0] * 3),
                    dict(type="leg_joint_info", leg_joint_info=joints),
                ):
                    self.sock.sendto(json.dumps(data).encode(), addr)

    def close(self):
        self.shutdown.set()
        self.thread.join(1)
        self.sock.close()

    def axes(self):
        return [f["joystick"] for f in self.frames if f["type"] == "remote"]


class Keys:
    def __init__(self):
        self.read = lambda: ""


class DirectTests(unittest.TestCase):
    def setUp(self):
        self.peer = Peer()
        self.peer.thread.start()
        self.addCleanup(self.peer.close)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("127.0.0.1", 0))
            self.recv_port = sock.getsockname()[1]

    def wait(self, condition):
        deadline = time.monotonic() + 3
        while not condition():
            if time.monotonic() >= deadline:
                self.fail("Timed out waiting for UDP feedback")
            time.sleep(0.01)

    def test_timer_control_loss_and_parent_close(self):
        peer = self.peer
        peer.mode = "stand_up"
        client = NativeBackend("127.0.0.1", peer.port, self.recv_port, True, False, True)
        client.start()
        self.addCleanup(client.close)
        self.wait(lambda: client.request("status")["connected"])
        status = client.request("status")
        self.assertEqual(status["joint_position"], [0, 1, 2] * 4)
        wire_move = [0.25, -0.125, -0.375, 0.5]
        move = dict(axes=[0.125, -0.25, 0.375, -0.5], buttons=[0] * 14, duration_s=0.25)
        with self.assertRaises(RuntimeError):
            client.request("remote_input", **move)
        client.request("arm")
        self.wait(lambda: client.request("status")["is_sdk_mode"])
        client.request("drive", forward=0.1, lateral=-0.15, yaw=0.2, duration_s=0.1)
        self.wait(lambda: peer.axes()[-2:] == [[-0.2, -0.1, 0.15, 0], [0] * 4])
        with self.assertRaises(RuntimeError):
            client.request("remote_input", **move, deadline_monotonic_ns=time.monotonic_ns() - 1)
        client.request(
            "remote_input", **move, deadline_monotonic_ns=time.monotonic_ns() + 100_000_000
        )
        self.wait(lambda: peer.axes()[-2:] == [wire_move, [0] * 4])
        client.request("remote_input", **move)
        peer.function = "remote"
        self.wait(lambda: not client.request("status")["arm_requested"])
        self.assertEqual(peer.axes()[-1], [0] * 4)
        client.request("arm")
        self.wait(lambda: client.request("status")["is_sdk_mode"])
        client.request("remote_input", **move)
        peer.feedback = False
        self.wait(lambda: not client.request("status")["connected"])
        self.assertFalse(client.request("status")["arm_requested"])
        with self.assertRaises(RuntimeError):
            client.request("arm")
        peer.feedback = True
        self.wait(lambda: client.request("status")["connected"])
        with self.assertRaises(RuntimeError):
            client.request("remote_input", **move)
        client.request("arm")
        client.request("remote_input", **move)
        client.close()
        self.wait(lambda: peer.axes()[-2:] == [wire_move, [0] * 4])

    def test_keyboard_r2c_to_wire(self):
        peer = self.peer

        def keyboard(session, inbox, deadline):
            keys = Keys()
            kb = KeyboardSession(session, inbox, deadline, keys, native=True)
            while not kb.status.get("connected"):
                kb.sample(deadline, starting=True)
            self.assertTrue(kb.run_key("2"))
            # Reference UDP packets captured from the OEM v1.1.0 keyboard inputs on loopback.
            for key, wire in {
                "w": [0, -0.5, 0, 0],
                "s": [0, 0.5, 0, 0],
                "a": [0, 0, -0.5, 0],
                "d": [0, 0, 0.5, 0],
                "q": [-0.5, 0, 0, 0],
                "e": [0.5, 0, 0, 0],
            }.items():
                start = len(peer.axes())
                keys.read = lambda: "c" if wire in peer.axes()[start:] else ""
                kb.run_directions(key)
                frames = peer.axes()[start:]
                self.assertIn(wire, frames, key)
                self.assertTrue(all(frame == wire or frame == [0] * 4 for frame in frames), key)
                self.assertEqual(frames[-1], [0] * 4, key)
            start = len(peer.axes())
            inputs = iter(("a", "e", "c"))
            expected = iter(([0, -0.5, 0, 0], [0, -0.5, -0.5, 0], [0.5, -0.5, -0.5, 0]))
            wanted = next(expected)

            def next_key():
                nonlocal wanted
                if wanted is not None and wanted in peer.axes()[start:]:
                    wanted = next(expected, None)
                    return next(inputs)
                return ""

            keys.read = next_key
            kb.run_directions("w")
            self.assertIsNone(wanted)
            self.assertEqual(peer.axes()[-1], [0] * 4)
            keys.read = lambda: "c" if [-0.5, 0.5, 0.5, 0] in peer.axes() else ""
            kb.run_directions("sdq")
            self.assertIn([-0.5, 0.5, 0.5, 0], peer.axes())
            keys.read = lambda: ""
            self.assertTrue(kb.run_key("1"))
            confirm = iter(("0", "y"))
            keys.read = lambda: next(confirm, "")
            kb.run()
            self.assertEqual(kb.status["control_mode"], 4)
            self.assertTrue(kb.disarmed())

        opts = {r2c.MOTION_ENV: "1", r2c.FULL_INPUT_ENV: "1", r2c.ESTOP_ENV: "1"}
        with patch.dict(os.environ, opts), r2c.edge_profile(r2c.KEYBOARD_NATIVE_PROFILE) as path:
            config = yaml.safe_load(path.read_text())
            config["hardware"]["config"].update(
                host="127.0.0.1", send_port=peer.port, recv_port=self.recv_port
            )
            path.write_text(yaml.safe_dump(config))
            r2c.run_loopback(15, r2c.KEYBOARD_NATIVE_PROFILE, path, keyboard=keyboard)
        self.assertEqual(
            [f["cmd"] for f in peer.frames if f["type"] == "cmd"], [0xB3, 0x7A, 0x6A, 0x5A]
        )
