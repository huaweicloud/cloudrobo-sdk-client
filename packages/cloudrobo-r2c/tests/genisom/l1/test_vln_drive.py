"""Replay SDK wire messages on a pseudo-terminal and an in-memory L1 only."""

import math
import os
import termios
import time
import tty
import unittest
from unittest.mock import Mock, patch

import numpy as np
from cloudrobo_r2c.cloudroboclient import load_yaml
from cloudrobo_r2c.common.models import Actions, ExtensionValue
from cloudrobo_r2c.robots.genisom.l1 import CONFIG_DIR
from cloudrobo_r2c.robots.genisom.l1.sensors import PoseSample
from cloudrobo_r2c.robots.genisom.l1.vln_adapter import create_adapter
from cloudrobo_r2c.sync_client import SyncRobotClient
from cloudrobo_r2c.translators.translator_factory import DeviceTranslatorFactory

CONFIG_PATH = CONFIG_DIR / "genisom_l1_vln.yaml"
PATH = [[0.25, 0, 0, 1]] * 8


class VLNDriveTests(unittest.TestCase):
    def setUp(self):
        self.config = load_yaml(CONFIG_PATH)
        self.config["hardware"]["config"]["navigation_sensors"]["rtsp_url"] = (
            "rtsp://127.0.0.1/example"
        )
        self.translator = DeviceTranslatorFactory.create_device_translator(self.config)
        self.enterContext(patch("socket.socket", side_effect=AssertionError("network use in test")))

    def connect(self, motion, *, follow_xy=False):
        conf = {**self.config["hardware"]["config"], "backend": "sim", "allow_motion": motion}
        if motion:
            conf["yaw_encoding"] = "half_angle"
        if follow_xy:
            conf["follow_xy"] = True
        adapter = create_adapter(conf)
        adapter.sensors = Mock()

        def sample(*args):
            return PoseSample((0, 0, 0, 0, 0, 0, 1), time.monotonic())

        adapter.sensors.reference.side_effect = sample
        adapter.sensors.current_pose.side_effect = sample
        if motion:
            self.master, slave = os.openpty()
            self.addCleanup(os.close, self.master)

            def open_terminal():
                adapter._terminal = slave
                adapter._attributes = termios.tcgetattr(slave)
                tty.setcbreak(slave)

            self.enterContext(patch.object(adapter, "_open_terminal", side_effect=open_terminal))
            self.enterContext(patch("os.tcgetpgrp", return_value=os.getpgrp()))
        self.adapter = adapter
        adapter.connect()
        self.addCleanup(adapter.disconnect)

    def send(self, obs_id, value=None):
        if value is None:
            value = PATH
        field = (
            ("genisom_l1_primitive", ExtensionValue.from_string(value))
            if isinstance(value, str)
            else ("vln_action", ExtensionValue.from_ndarray(np.array(value, dtype=np.float32)))
        )
        action = Actions(timestamp=time.time_ns() // 1_000_000, id=obs_id, extensions=dict([field]))
        wire = Actions.from_protobuf(action.to_protobuf().SerializeToString())
        self.adapter.send_action(
            self.translator.r2c_to_device(
                {
                    "id": wire.id,
                    "timestamp": wire.timestamp,
                    "extensions": wire.extensions,
                }
            )
        )

    def wait(self, predicate):
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            with self.adapter.lock:
                if predicate():
                    return
            time.sleep(0.01)
        self.fail("Simulated terminal/controller timed out")

    def test_sdk_path_tty_approval_new_path_isolation_and_cloud_stop(self):
        self.connect(True)
        self.send(41, [[0.25, 0, 0, 0.94]] * 8)
        self.assertFalse(self.adapter.backend.armed)
        os.write(self.master, b"g\n")
        self.wait(lambda: self.adapter.backend.velocity[0] > 0)
        self.send(42, [[-0.25, 0, 0, 1]] * 8)
        with self.adapter.lock:
            self.assertEqual(self.adapter._candidate[0], 41)
        self.send(42, "stop")
        self.assertFalse(self.adapter.backend.armed)
        self.assertEqual(self.adapter.backend.velocity, [0, 0, 0])
        self.send(43)
        os.write(self.master, b"g\n")
        self.wait(lambda: self.adapter.backend.velocity[0] > 0)
        os.write(self.master, b"c")
        self.wait(lambda: not self.adapter.backend.armed)

    def test_xy_follow_requires_one_tty_approval_and_uses_new_route(self):
        logs = self.enterContext(
            self.assertLogs("cloudrobo_r2c.robots.genisom.l1.vln_adapter", "INFO")
        )
        self.connect(True, follow_xy=True)
        # In the real trace the first point was already within position tolerance,
        # while its half-angle would otherwise command a turn near 180 degrees.
        self.send(41, [[0.02, 0, 0.94, 0.01]] + [[0.25, 0, 0.94, 0.01]] * 7)
        self.assertFalse(self.adapter.backend.armed)
        os.write(self.master, b"g")
        self.wait(lambda: self.adapter._pinned)
        self.assertFalse(self.adapter.backend.armed)

        os.write(self.master, b"\n")
        self.wait(lambda: self.adapter.backend.velocity[0] > 0)
        self.assertEqual(self.adapter.backend.velocity[2], 0)

        self.send(42, [[0.25, 0.12, 0.94, 0.01]] * 8)
        self.wait(lambda: self.adapter.backend.velocity[1] > 0)
        with self.adapter.lock:
            self.assertTrue(self.adapter.backend.armed)
            self.assertEqual(self.adapter._candidate[0], 42)
            forward, lateral, yaw = self.adapter.backend.velocity
            self.assertLessEqual(math.hypot(forward, lateral), 0.10 + 1e-9)
            self.assertEqual(yaw, 0)

        os.write(self.master, b"c")
        self.wait(lambda: not self.adapter.backend.armed)
        self.send(43)
        self.assertFalse(self.adapter.backend.armed)
        self.assertEqual(self.adapter.backend.velocity, [0, 0, 0])
        events = [entry.getMessage().split()[:3] for entry in logs.records]
        for event in (
            ["VLN", "PATH", "id=41"],
            ["VLN", "SELECT", "id=41"],
            ["VLN", "REQUEST_CONTROL", "id=41"],
            ["VLN", "CONTROL_CONFIRMED", "id=41"],
            ["VLN", "TRACK", "id=41"],
            ["VLN", "UPDATE", "id=42"],
            ["VLN", "TRACK", "id=42"],
            ["VLN", "STOP", "operator_cancel"],
        ):
            self.assertIn(event, events)

    def test_xy_follow_disarms_on_zero_or_stale_route(self):
        self.connect(True, follow_xy=True)
        for obs_id, failure in ((41, "zero"), (44, "stale")):
            with self.subTest(failure=failure):
                self.send(obs_id)
                os.write(self.master, b"g\n")
                self.wait(lambda: self.adapter.backend.velocity[0] > 0)
                if failure == "zero":
                    self.send(obs_id + 1, [[0, 0, 0, 0]] * 8)
                else:
                    stale = PoseSample((0, 0, 0, 0, 0, 0, 1), time.monotonic() - 3.1)
                    with patch.object(self.adapter.sensors, "reference", return_value=stale):
                        with self.assertRaisesRegex(ValueError, "no current aligned observation"):
                            self.send(obs_id + 1)
                self.assertFalse(self.adapter.backend.armed)
                self.assertIsNone(self.adapter._candidate)

                self.send(obs_id + 2)
                self.assertFalse(self.adapter.backend.armed)
                self.assertEqual(self.adapter.backend.velocity, [0, 0, 0])

    def test_xy_follow_route_refresh_cannot_extend_operator_approval(self):
        self.connect(True, follow_xy=True)
        self.send(41)
        os.write(self.master, b"g\n")
        self.wait(lambda: self.adapter.backend.velocity[0] > 0)
        approved_until = self.adapter._follow_deadline
        self.assertGreater(approved_until, time.monotonic())

        self.send(42)
        with self.adapter.lock:
            self.assertEqual(self.adapter._follow_deadline, approved_until)
            self.adapter._follow_deadline = time.monotonic() - 0.001
        self.wait(lambda: not self.adapter.backend.armed)
        self.send(43)
        self.assertFalse(self.adapter.backend.armed)
        self.assertEqual(self.adapter.backend.velocity, [0, 0, 0])

    def test_replay_image_loss_and_local_disconnect_disarm(self):
        self.connect(True)
        self.send(41)
        os.write(self.master, b"g\n")
        self.wait(lambda: self.adapter.backend.armed)
        with self.assertRaises(ValueError):
            self.send(41)
        self.assertFalse(self.adapter.backend.armed)
        self.send(42)
        os.write(self.master, b"g\n")
        self.wait(lambda: self.adapter.backend.armed)
        self.adapter.sensors.frame.return_value = None
        self.wait(lambda: not self.adapter.backend.armed)
        self.adapter.sensors.frame.return_value = object()
        self.send(43)
        os.write(self.master, b"g\n")
        self.wait(lambda: self.adapter.backend.armed)
        self.adapter.disconnect()
        self.assertFalse(self.adapter.backend.armed)
        self.assertEqual(self.adapter.backend.velocity, [0, 0, 0])

    def test_preview_has_no_tty_no_arming_and_rejects_oem(self):
        self.connect(False)
        self.send(41)
        self.assertIsNone(self.adapter._terminal)
        self.assertIsNone(self.adapter._candidate)
        with self.assertRaisesRegex(ValueError, "proposals and stop"):
            self.send(42, "stand_up")
        self.assertFalse(self.adapter.backend.armed)

    def test_flash_timestamp_units_and_freshness_over_sdk_wire(self):
        self.connect(True)
        received_ms = 1_750_000_000_000
        sent_ms = received_ms - 218
        self.enterContext(patch("time.time_ns", return_value=received_ms * 1_000_000))
        names = [f"{axis}{i}" for i in range(8) for axis in ("x", "y", "yaw_sin", "yaw_cos")]
        cases = (
            ("ms", sent_ms, True),
            ("ns with sub-millisecond precision", sent_ms * 1_000_000 + 736_441, True),
            ("ms just within age limit", received_ms - 2999, True),
            ("ms at future allowance", received_ms + 500, True),
            ("ns just within age limit", (received_ms - 3000) * 1_000_000 + 1, True),
            ("ns at future allowance", (received_ms + 500) * 1_000_000, True),
            ("ns at age limit", (received_ms - 3000) * 1_000_000, False),
            ("ms at age limit", received_ms - 3000, False),
            ("ns just beyond future allowance", (received_ms + 500) * 1_000_000 + 1, False),
            ("ms beyond future allowance", received_ms + 501, False),
            ("unsupported microseconds", sent_ms * 1000, False),
            ("unsupported seconds", sent_ms // 1000, False),
        )
        for obs_id, (label, stamp, accepted) in enumerate(cases, start=1):
            with self.subTest(label=label):
                action = Actions.from_dict(
                    dict(
                        id=obs_id,
                        timestamp=stamp,
                        joint_states=dict(names=names, position=[[0.25, 0.0, 0.0, 1.0] * 8]),
                        end_effector_states=dict(
                            names=["call_method", "reset_status"], position=[[1, 0]]
                        ),
                    )
                )
                wire = Actions.from_protobuf(action.to_protobuf().SerializeToString())
                step = SyncRobotClient._extract_action_step(None, wire, 0)
                command = self.translator.r2c_to_device(step)
                self.assertEqual(command["timestamp"], stamp)
                if accepted:
                    self.adapter.send_action(command)
                    self.assertEqual(self.adapter._candidate[0], obs_id)
                else:
                    with self.assertRaises(ValueError):
                        self.adapter.send_action(command)
                    self.assertIsNone(self.adapter._candidate)
                self.assertFalse(self.adapter.backend.armed)

    def test_stalled_control_loop_cannot_resume_a_previously_approved_path(self):
        self.connect(True)
        self.send(41)
        os.write(self.master, b"g\n")
        self.wait(lambda: self.adapter.backend.velocity[0] > 0)
        with self.adapter.lock:
            time.sleep(0.2)
            self.assertEqual(self.adapter.backend.request("status")["body_velocity"], [0, 0, 0])
        self.wait(lambda: not self.adapter.backend.armed)
        self.send(42)
        self.assertFalse(self.adapter.backend.armed)


if __name__ == "__main__":
    unittest.main()
