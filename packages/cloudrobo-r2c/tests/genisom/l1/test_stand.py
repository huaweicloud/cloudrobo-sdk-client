"""CloudRobo SDK single-standing round-trip using only in-memory telemetry."""

import json
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cloudrobo_r2c.cloudroboclient import load_yaml
from cloudrobo_r2c.common.models import Actions, Observations
from cloudrobo_r2c.robots.genisom.l1 import CONFIG_DIR
from cloudrobo_r2c.robots.genisom.l1.backend import SimBackend
from cloudrobo_r2c.robots.genisom.l1.stand_adapter import READY, STAND, StandClient, _wire_value
from cloudrobo_r2c.robots.genisom.l1.vln import prepare_config

ROOT = Path(__file__).resolve().parents[3]


class StandApprovalTests(unittest.TestCase):
    def test_site_confirmation_requires_enabled_foreground_stand_and_no_repeat_prompt(self):
        args = SimpleNamespace(
            command="stand",
            config=CONFIG_DIR / "genisom_l1_stand.yaml",
            execute=True,
            site_confirmed=True,
        )
        with ExitStack() as context:
            context.enter_context(patch("os.isatty", return_value=True))
            context.enter_context(patch.dict("os.environ", GENISOM_L1_ENABLE_MOTION="1"))
            foreground = context.enter_context(
                patch(
                    "cloudrobo_r2c.robots.genisom.l1.stand_adapter.foreground_tty",
                    return_value=True,
                )
            )
            prompt = context.enter_context(patch("builtins.input", return_value="STAND"))
            cfg = prepare_config(args, ROOT)
            self.assertTrue(cfg["hardware"]["config"]["stand_local_approved"])
            self.assertFalse(cfg["runtime"]["dry_run"])
            prompt.assert_not_called()
            args.site_confirmed = False
            prepare_config(args, ROOT)
            prompt.assert_called_once()
            args.site_confirmed = True
            foreground.return_value = False
            with self.assertRaisesRegex(ValueError, "foreground"):
                prepare_config(args, ROOT)
            foreground.return_value = True
            with patch.dict("os.environ", GENISOM_L1_ENABLE_MOTION="0"):
                with self.assertRaisesRegex(ValueError, "ENABLE_MOTION"):
                    prepare_config(args, ROOT)
            args.execute = False
            with self.assertRaisesRegex(ValueError, "stand --execute"):
                prepare_config(args, ROOT)


class Feedback(SimBackend):
    def __init__(self):
        super().__init__()
        self.control_mode = 7
        self.rx = time.monotonic()
        self.ops = []
        self.online = True

    def request(self, op, **args):
        if op != "status":
            self.ops.append((op, args))
        result = super().request(op, **args)
        if op == "status":
            result.update(
                connected=self.online,
                feedback_rx_mono=self.rx,
                odom_rx_mono=self.rx,
                arm_requested=self.armed,
                allow_motion=True,
            )
        return result


class StandTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch("socket.socket", side_effect=AssertionError("unexpected socket access"))
        )
        self.enterContext(
            patch("cloudrobo_r2c.robots.genisom.l1.stand_adapter.StandAdapter._watch")
        )
        self.config = load_yaml(CONFIG_DIR / "genisom_l1_stand.yaml")
        self.config["hardware"]["config"].update(backend="sim", allow_motion=True)
        self.config["runtime"]["dry_run"] = False
        self.session = Mock()
        self.client = StandClient.from_config(robot_config=self.config, session=self.session)
        self.edge = self.client.hardware_adapter
        self.edge.backend = self.backend = Feedback()
        self.edge.connect()
        self.addCleanup(self.edge.disconnect)

    def obs(self):
        self.backend.rx = time.monotonic()
        self.client._publish_latest_observation()
        msg = self.session.publish_observations.call_args.args[0]
        return Observations.from_protobuf(msg.to_protobuf().SerializeToString())

    def action(self, obs, *, value=1.0, stamp=None, **fields):
        data = {
            "timestamp": time.time_ns() // 1_000_000 if stamp is None else stamp,
            "id": obs.id,
            "chunk_size": 1,
            "joint_states": {"names": [STAND], "position": [[value]]},
            **fields,
        }
        act = Actions.from_dict(data)
        return Actions.from_protobuf(act.to_protobuf().SerializeToString())

    def apply(self, action):
        self.client._enqueue_action_chunk(action)
        return self.client._apply_one_action_step()

    def advance(self, delta=0):
        self.backend.rx = time.monotonic() + delta
        self.edge._advance(self.backend.request("status"), self.backend.rx)

    def test_real_sdk_path_exactly_once_waits_for_new_control_and_posture_feedback(self):
        obs = self.obs()
        self.assertEqual(obs.end_effector_states.names, [READY])
        self.assertEqual(obs.end_effector_states.position, [1.0])
        action = self.action(obs)
        self.assertTrue(self.apply(action))
        self.assertEqual(self.edge.phase, "acquiring")
        self.assertTrue(self.apply(action))
        self.assertEqual(self.backend.ops, [("arm", {})])
        self.edge._advance(self.backend.request("status"), time.monotonic())
        self.assertEqual(self.edge.phase, "acquiring")
        self.advance()
        self.assertEqual(self.edge.phase, "standing")
        self.assertEqual(self.backend.ops[-1], ("oem_command", {"name": "stand_up"}))
        self.backend.control_mode = 5
        self.advance(0.01)
        for _ in range(5):
            self.edge._advance(self.backend.request("status"), self.backend.rx + 0.21)
        self.assertEqual(self.edge.phase, "standing")
        self.advance(0.13)
        self.advance(0.27)
        self.assertEqual(self.edge.phase, "confirmed")
        self.assertEqual(
            self.backend.ops, [("arm", {}), ("oem_command", {"name": "stand_up"}), ("stop", {})]
        )
        self.assertTrue(self.apply(action))
        completed = self.obs()
        self.assertEqual(completed.end_effector_states.position, [0.0])
        status = json.loads(completed.extensions["genisom_l1_status"].ext_decode())
        self.assertEqual((status["stand_phase"], status["stand_action_id"]), ("confirmed", obs.id))

    def test_other_payloads_and_stale_reply_never_arm(self):
        obs = self.obs()
        flash = [f"{field}{i}" for i in range(8) for field in ("x", "y", "yaw_sin", "yaw_cos")]
        for payload in (
            {"chunk_size": 2, "joint_states": {"names": [STAND], "position": [[1], [1]]}},
            {"joint_states": {"names": flash, "position": [[1.0] * 32]}},
            {"end_effector_states": {"names": ["call_method"], "position": [[1]]}},
            {"joint_states": {"names": [STAND], "position": [[1]], "velocity": [[1]]}},
            {"joint_states": {"names": [STAND], "position": [[2]]}},
        ):
            a = self.action(obs, **payload)
            self.assertEqual(_wire_value(a), -1)
            self.assertFalse(self.apply(a))
        self.assertTrue(self.apply(self.action(obs, value=0)))
        self.assertFalse(self.apply(self.action(obs, stamp=1)))
        self.edge._reference = (obs.id, time.monotonic() - 4)
        self.assertFalse(self.apply(self.action(obs)))
        self.obs()
        self.assertFalse(self.apply(self.action(obs)))
        self.assertEqual(self.backend.ops, [])

    def test_only_optional_gamepad_warning_preserves_ready(self):
        request = self.backend.request
        warning = dict(level="warn", module="app", submodule="logitech_connect", error_code=8194)

        def with_warning(op, **kw):
            return {**request(op, **kw), "faults": [warning]}

        with patch.object(self.backend, "request", side_effect=with_warning):
            self.assertEqual(self.obs().end_effector_states.position, [1.0])
            warning["level"] = "error"
            self.assertEqual(self.obs().end_effector_states.position, [0.0])

    def test_initial_modes_feedback_loss_and_read_only(self):
        for mode in (1, 3, 4, 5, 6):
            self.backend.control_mode = mode
            obs = self.obs()
            self.assertEqual(obs.end_effector_states.position, [0.0])
            self.assertFalse(self.apply(self.action(obs)))
        self.backend.control_mode = 2
        self.client.dry_run = True
        obs = self.obs()
        self.assertTrue(self.apply(self.action(obs)))
        self.assertEqual(self.backend.ops, [])
        self.client.dry_run = False
        self.assertTrue(self.apply(self.action(obs)))
        self.backend.online = False
        self.advance()
        self.assertEqual(self.edge.phase, "aborted")
        self.backend.online = True
        self.assertTrue(self.apply(self.action(self.obs())))
        self.assertEqual(self.backend.ops, [("arm", {}), ("stop", {})])


if __name__ == "__main__":
    unittest.main()
