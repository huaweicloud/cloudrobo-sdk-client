"""Offline acceptance checks for the R2C 0.2.8 subscription/response example."""

import hashlib
import importlib.util
import io
import json
import tempfile
import time
from contextlib import redirect_stdout
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import Mock, patch

from cloudrobo_r2c.cloudroboclient import load_yaml
from cloudrobo_r2c.common.models import Actions, ExtensionValue, Observations
from cloudrobo_r2c.robots.genisom.l1 import CONFIG_DIR
from cloudrobo_r2c.translators.translator_factory import DeviceTranslatorFactory

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "genisom" / "l1"
SPEC = importlib.util.spec_from_file_location(
    "genisom_l1_cloud_adapter", EXAMPLES / "genisom_l1_cloud_adapter.py"
)
example = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(example)


def observation(number, **state):
    status = dict(
        backend="native",
        connected=True,
        control_mode=1,
        allow_motion=False,
        armed=False,
        arm_requested=False,
        dry_run=True,
    )
    status.update(state)
    return Observations(
        id=number,
        task="unit-test",
        timestamp=time.time_ns() // 1_000_000,
        extensions={"genisom_l1_status": ExtensionValue.from_string(json.dumps(status))},
    )


class CloudExampleTests(TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "artificial-test-plan.json"
        self.template = Path(self.temp.name) / "unsigned.json"
        self.doc = {"approved": False, "actions": [{"id": name} for name in ("A", "B", "C")]}
        self.template.write_text(json.dumps(self.doc))
        self.doc.update(
            approved=True,
            approved_by="unit-test-fixture",
            approved_at="2000-01-01T00:00:00Z",
            project_id="r2c",
            device_id="local",
        )
        for row, value in zip(
            self.doc["actions"], ("balance_stand_mode", "move_mode", "stop"), strict=True
        ):
            row.update(
                primitive=value,
                path="fixture",
                load="fixture",
                initial_modes=[1],
                expected_modes=[1],
                min_hold_s=1,
            )
        self.path.write_text(json.dumps(self.doc))
        self.output = io.StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.enterContext(
            patch("socket.socket", side_effect=AssertionError("offline test opened a socket"))
        )

    def arguments(self, *argv):
        return example.build_parser().parse_args(argv)

    def client(self, args):
        wire = []
        review = example.Review(
            args,
            example.load_plan(args),
            lambda msg: wire.append(Actions.from_protobuf(msg.to_protobuf().SerializeToString())),
        )
        return review, wire

    def test_two_preview_cycles_use_unmapped_markers(self):
        example.run(self.arguments("--rounds", "2"))
        lines = [json.loads(line) for line in self.output.getvalue().splitlines()]
        self.assertEqual(
            [row["action_id"] for row in lines[:-1]], ["DEMO-A", "DEMO-B", "DEMO-C"] * 2
        )
        self.assertEqual([row["observation_id"] for row in lines[:-1]], list(range(1, 7)))
        self.assertEqual(lines[-1], {"event": "preview_complete", "count": 6, "hardware": False})
        translator = DeviceTranslatorFactory.create_device_translator(
            load_yaml(CONFIG_DIR / "genisom_l1.yaml")
        )
        marker = example.action(4, example.MARKER, "demo-A")
        self.assertEqual(
            translator.r2c_to_device({"timestamp": 1, "extensions": marker.extensions}),
            {"timestamp": 1},
        )

    def test_rejects_unsigned_too_short_duplicate_or_mismatched_plan_before_connecting(self):
        args = self.arguments(
            "--mode", "approved", "--manifest", str(self.path), "--exclusive-session"
        )
        for change in (
            {"approved": False},
            {"device_id": "other"},
            {"actions": self.doc["actions"][:2]},
            {"actions": self.doc["actions"][:1] * 3},
            {"approved_at": "2000-01-01"},
        ):
            with self.subTest(change=tuple(change)):
                self.path.write_text(json.dumps(self.doc | change))
                with self.assertRaises(ValueError):
                    example.run(args)
        with self.assertRaisesRegex(ValueError, "unsigned"):
            example.run(self.arguments("--mode", "dry-run", "--manifest", str(self.template)))
        with self.assertRaisesRegex(ValueError, "signed"):
            example.run(self.arguments("--mode", "approved"))

    def test_session_requires_exclusive_publisher_and_matching_bundle_identity(self):
        with self.assertRaisesRegex(ValueError, "exclusive"):
            example.run(self.arguments("--mode", "dry-run"))
        session = Mock(project_id="different", device_id="local")
        with patch.object(example.R2CClient, "connect", return_value=session):
            with self.assertRaisesRegex(ValueError, "identity"):
                example.run(
                    self.arguments(
                        "--mode", "dry-run", "--bundle", "fixture", "--exclusive-session"
                    )
                )
        session.subscribe_observations.assert_not_called()
        session.close.assert_called_once()

    def test_live_session_publishes_fresh_signed_sequence_only_on_observations(self):
        args = self.arguments(
            "--mode",
            "dry-run",
            "--manifest",
            str(self.path),
            "--rounds",
            "2",
            "--exclusive-session",
        )
        session = Mock(project_id="r2c", device_id="local")

        def receive(callback, **options):
            self.assertEqual(options, {"target_device_id": "local", "decode_images": False})
            session.publish_actions.assert_not_called()
            for i in (1, 1, 2, 3, 4, 5, 6):
                callback(
                    observation(
                        i, safety_manifest_sha256=hashlib.sha256(self.path.read_bytes()).hexdigest()
                    )
                )

        session.subscribe_observations.side_effect = receive
        with patch.object(example.R2CClient, "connect", return_value=session):
            example.run(args)
        messages = [call.args[0] for call in session.publish_actions.call_args_list]
        self.assertEqual([m.id for m in messages], list(range(1, 7)))
        self.assertEqual(
            [m.extensions[example.PRIMITIVE].to_string() for m in messages],
            ["balance_stand_mode", "move_mode", "stop"] * 2,
        )
        digest = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.assertEqual(
            [m.extensions["genisom_l1_review_sha256"].to_string() for m in messages], [digest] * 6
        )
        self.assertEqual(
            [m.extensions["genisom_l1_review_action_id"].to_string() for m in messages],
            list("ABCABC"),
        )
        session.close.assert_called_once()

    def test_dry_run_refuses_runtime_contradictions_and_stale_observations(self):
        args = self.arguments("--mode", "dry-run", "--manifest", str(self.path))
        for state in (
            {"allow_motion": True},
            {"dry_run": False},
            {"dry_run": None},
            {"armed": True},
            {"connected": False},
            {"backend": "other"},
            {"safety_manifest_sha256": "different"},
        ):
            review, wire = self.client(args)
            review.handle(observation(7, **state))
            self.assertIsInstance(review.error, ValueError)
            self.assertEqual(wire, [])
        review, wire = self.client(args)
        old = observation(8)
        old.timestamp -= 10000
        review.handle(old)
        self.assertIsInstance(review.error, ValueError)
        self.assertEqual(wire, [])

    def test_approved_sequence_requires_arming_feedback_and_signed_settling_time(self):
        args = self.arguments("--mode", "approved", "--manifest", str(self.path))
        review, wire = self.client(args)

        def incoming(i, armed):
            return observation(
                i,
                armed=armed,
                arm_requested=armed,
                allow_motion=True,
                dry_run=False,
                safety_manifest_sha256=review.digest,
                safety_ready=True,
                safety_index={5: 1, 6: 2, 7: 3}.get(i, 0),
            )

        with patch.object(example.time, "monotonic") as now:
            now.return_value = 0.0
            review.handle(incoming(1, False))
            review.handle(incoming(2, False))
            review.handle(incoming(3, True))
            review.handle(incoming(4, True))
            now.return_value = 1.0
            review.handle(incoming(5, True))
            now.return_value = 2.0
            review.handle(incoming(6, True))
            now.return_value = 3.0
            review.handle(incoming(7, False))
        self.assertIsNone(review.error)
        self.assertTrue(review.finished.is_set())
        review.close()
        wire = [m for m in wire if example.PRIMITIVE in m.extensions]
        self.assertEqual([m.id for m in wire], [1, 3, 5, 6])
        self.assertEqual(
            [m.extensions[example.PRIMITIVE].to_string() for m in wire],
            ["arm", "balance_stand_mode", "move_mode", "stop"],
        )

    def test_approved_refuses_foreign_control_and_stops_after_interruption(self):
        args = self.arguments("--mode", "approved", "--manifest", str(self.path))
        for state in ({"armed": True}, {"arm_requested": True}, {"control_mode": 4}):
            review, wire = self.client(args)
            review.handle(
                observation(
                    1,
                    allow_motion=True,
                    dry_run=False,
                    safety_index=0,
                    safety_ready=True,
                    safety_manifest_sha256=review.digest,
                    **state,
                )
            )
            review.close()
            self.assertIsInstance(review.error, ValueError)
            self.assertEqual(wire, [])
        review, wire = self.client(args)
        review.handle(
            observation(
                1,
                allow_motion=True,
                dry_run=False,
                safety_index=0,
                safety_ready=True,
                safety_manifest_sha256=review.digest,
            )
        )
        review.close()
        review.handle(observation(2, allow_motion=True, dry_run=False, armed=True))
        self.assertEqual(
            [(m.id, m.extensions[example.PRIMITIVE].to_string()) for m in wire],
            [(1, "arm"), (-1, "stop")],
        )


if __name__ == "__main__":
    main(verbosity=2)
