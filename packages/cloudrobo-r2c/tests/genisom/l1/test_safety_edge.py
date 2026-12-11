"""Device-side posture manifest and feedback checks using only the in-memory L1."""

import hashlib
import importlib.util
import json
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from cloudrobo_r2c.cloudroboclient import load_yaml
from cloudrobo_r2c.common.models import Actions, Observations
from cloudrobo_r2c.robots.genisom.l1 import CONFIG_DIR
from cloudrobo_r2c.robots.genisom.l1.backend import SimBackend
from cloudrobo_r2c.robots.genisom.l1.safety_adapter import create_adapter
from cloudrobo_r2c.translators.translator_factory import DeviceTranslatorFactory

ROOT = Path(__file__).resolve().parents[3]


class SimulatedTransport(SimBackend):
    """Expose the native status field names without opening UDP or using hardware."""

    def request(self, op, **fields):
        reply = super().request(op, **fields)
        if op == "status":
            reply.update(allow_motion=True, arm_requested=self.armed)
        return reply


class SafetyEdgeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch("socket.socket", side_effect=AssertionError("offline test opened a socket"))
        )
        self.manifest = Path(self.enterContext(TemporaryDirectory())) / "site.json"
        rows = [
            {
                "id": label,
                "primitive": action,
                "initial_modes": [start],
                "expected_modes": [end],
                "min_hold_s": 0.025,
                "path": "simulator only",
                "load": "none",
            }
            for label, action, start, end in (
                ("A", "lock_mode", 1, 3),
                ("B", "stand_up", 3, 1),
                ("C", "stop", 1, 1),
            )
        ]
        self.manifest.write_text(
            json.dumps(
                dict(
                    approved=True,
                    approved_by="offline-fixture",
                    approved_at="2026-12-02T12:00:00+08:00",
                    project_id="fixture",
                    device_id="sim",
                    actions=rows,
                )
            )
        )
        self.digest = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        self.config = dict(
            backend="sim",
            allow_motion=True,
            safety_manifest=str(self.manifest),
            safety_project_id="fixture",
            safety_device_id="sim",
            safety_rounds=2,
            safety_timeout_s=0.6,
        )

    def connect(self, **overrides):
        self.edge = create_adapter({**self.config, **overrides})
        self.edge.connect()
        self.addCleanup(self.edge.disconnect)

    def send(self, value, label, **overrides):
        state = self.edge.get_observation()
        self.edge.send_action(
            dict(
                {
                    "id": state["safety_observation_id"],
                    "timestamp": time.time_ns() // 1_000_000,
                    "primitive": value,
                    "review_action_id": label,
                    "review_sha256": self.digest,
                },
                **overrides,
            )
        )

    def wait_index(self, expected):
        deadline = time.monotonic() + 0.4
        while time.monotonic() < deadline:
            obs = self.edge.get_observation()
            if obs["safety_ready"] and obs["safety_index"] == expected:
                return
            time.sleep(0.005)
        self.fail("Simulated signed pose was not confirmed")

    def test_two_rounds_require_exact_sequence_feedback_and_hold(self):
        self.connect()
        self.assertEqual(self.edge.get_observation()["safety_manifest_sha256"], self.digest)
        for round_no in range(2):
            self.send("arm", "acquire")
            for i, (primitive, label) in enumerate(
                [("lock_mode", "A"), ("stand_up", "B"), ("stop", "C")]
            ):
                self.send(primitive, label)
                state = self.edge.get_observation()
                self.assertFalse(state["safety_ready"])
                self.assertEqual(state["safety_index"], round_no * 3 + i)
                self.wait_index(round_no * 3 + i + 1)
        self.assertEqual(self.edge.phase, "complete")
        self.assertFalse(self.edge.backend.armed)

    def test_rejects_mismatched_manifest_illegal_primitive_and_replay(self):
        for extra in (
            dict(review_sha256="wrong"),
            dict(primitive="remote_control_right"),
            dict(primitive="stand_up", review_action_id="B"),
            dict(id=9001),
            dict(twist=[0, 0, 0, 0.1]),
            dict(remote=[0] * 18 + [0.1]),
            dict(timestamp=1),
        ):
            with self.subTest(extra=extra):
                self.connect()
                self.send("arm", "acquire")
                with self.assertRaises(ValueError):
                    self.send("lock_mode", "A", **extra)
                self.assertEqual((self.edge.phase, self.edge.index), ("aborted", 0))
                self.assertFalse(self.edge.backend.armed)
                self.assertEqual(self.edge.backend.control_mode, 1)
                self.edge.disconnect()

    def test_early_next_step_or_wrong_initial_mode_disarms(self):
        self.connect()
        self.send("arm", "acquire")
        self.send("lock_mode", "A")
        with self.assertRaisesRegex(ValueError, "settling"):
            self.send("stand_up", "B")
        self.assertFalse(self.edge.backend.armed)
        self.edge.disconnect()
        self.connect()
        self.edge.backend.control_mode = 4
        with self.assertRaisesRegex(ValueError, "initial modes"):
            self.send("arm", "acquire")
        self.assertFalse(self.edge.backend.armed)

    def test_absent_publisher_times_out_and_preemptive_stop_releases(self):
        self.connect(safety_timeout_s=0.1)
        self.send("arm", "acquire")
        deadline = time.monotonic() + 0.6
        while self.edge.backend.armed and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.edge.phase, "aborted")
        self.assertFalse(self.edge.backend.armed)
        self.edge.disconnect()
        self.connect()
        self.send("arm", "acquire")
        self.edge.send_action({"id": -1, "primitive": "stop"})
        self.assertFalse(self.edge.backend.armed)

    def test_default_read_only_and_manifest_required(self):
        with self.assertRaisesRegex(ValueError, "local signed"):
            create_adapter({"backend": "sim", "allow_motion": True})
        with self.assertRaisesRegex(ValueError, "project/device"):
            create_adapter({**self.config, "safety_device_id": "different"})
        self.connect(allow_motion=False, safety_manifest=None)
        self.edge.send_action({"review_action_id": "waiting"})
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.send("arm", "acquire")
        self.assertFalse(self.edge.backend.armed)

    def test_sdk_yaml_publisher_and_device_finish_together(self):
        spec = importlib.util.spec_from_file_location(
            "site_review_example", ROOT / "examples/genisom/l1/genisom_l1_cloud_adapter.py"
        )
        publisher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(publisher)
        self.enterContext(patch.object(publisher, "log"))
        args = publisher.build_parser().parse_args(
            [
                "--mode",
                "approved",
                "--rounds",
                "2",
                "--project-id",
                "fixture",
                "--device-id",
                "sim",
                "--manifest",
                str(self.manifest),
            ]
        )
        translator = DeviceTranslatorFactory.create_device_translator(
            load_yaml(CONFIG_DIR / "genisom_l1_safety.yaml")
        )
        self.enterContext(patch.dict(os.environ, GENISOM_L1_ENABLE_MOTION="1"))
        self.enterContext(
            patch(
                "cloudrobo_r2c.robots.genisom.l1.adapter.NativeBackend",
                return_value=SimulatedTransport(),
            )
        )
        self.connect(backend="native", host="127.0.0.1")

        def deliver(message):
            wire = Actions.from_protobuf(message.to_protobuf().SerializeToString())
            cmd = translator.r2c_to_device(
                dict(timestamp=wire.timestamp, id=wire.id, extensions=wire.extensions)
            )
            self.edge.send_action(cmd)

        review = publisher.Review(args, publisher.load_plan(args), deliver)
        deadline = time.monotonic() + 1.0
        while not review.finished.is_set() and time.monotonic() < deadline:
            raw = self.edge.get_observation()
            state = json.loads(raw["status_json"])
            raw["status_json"] = json.dumps({**state, "dry_run": False})
            observation = translator.device_to_r2c(raw)
            review.handle(Observations.from_protobuf(observation.to_protobuf().SerializeToString()))
            time.sleep(0.005)
        if review.error:
            raise review.error
        self.assertTrue(review.finished.is_set())
        self.assertEqual((review.sent, self.edge.index, self.edge.phase), (6, 6, "complete"))
        self.assertFalse(self.edge.backend.armed)


if __name__ == "__main__":
    unittest.main()
