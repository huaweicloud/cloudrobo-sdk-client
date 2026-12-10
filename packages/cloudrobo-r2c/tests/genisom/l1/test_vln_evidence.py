"""Offline verification of SDK factory loading, event fidelity, and photo/response association."""

import json
import math
import time
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import cv2
import numpy as np
from cloudrobo_r2c.cloudroboclient import load_yaml
from cloudrobo_r2c.common.models import Actions, Observations
from cloudrobo_r2c.common.models.wrappers.common import ExtensionValue
from cloudrobo_r2c.robots.genisom.l1 import CONFIG_DIR, evidence
from cloudrobo_r2c.robots.genisom.l1.evidence import _Journal, write_status
from cloudrobo_r2c.robots.genisom.l1.vln import main
from cloudrobo_r2c.sync_client import SyncRobotClient
from cloudrobo_r2c.translators.model_translator import ConfigurableModelTranslator
from cloudrobo_r2c.translators.translator_factory import DeviceTranslatorFactory


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.translator = self.make_translator(self.directory)

    def make_translator(self, directory, *, dry_run=True, **options):
        config = dict(load_yaml(CONFIG_DIR / "genisom_l1_vln.yaml"))
        config["runtime"]["dry_run"] = dry_run
        config["evidence"] = {"directory": str(directory), "source": "离线测试 <模拟>", **options}
        config["translator"]["custom_config"] = deepcopy(config)
        return DeviceTranslatorFactory.create_device_translator(
            config, translator_class="cloudrobo_r2c.robots.genisom.l1.evidence.EvidenceTranslator"
        )

    def observation(self, obs_id):
        now = time.time_ns() // 1_000_000
        _, jpg = cv2.imencode(".jpg", np.full((224, 224, 3), obs_id, np.uint8))
        state = {"connected": True, "armed": False, "body_velocity": [0, 0, 0]}
        return dict(
            vln_observation_id=obs_id,
            front_jpeg=jpg.tobytes(),
            odom_pose=[1, 2, 3, 0, 0, 0, 1],
            joint_names=[],
            joint_position=[],
            joint_velocity=[],
            joint_torque=[],
            env_id="session",
            task_id=10,
            robot_pos_world=[1, 2],
            flash_call_position=[0, 12343, 10],
            status_json=json.dumps(state),
            front_rx_ms=now,
            odom_rx_ms=now,
            imu_rx_ms=now,
        )

    def events(self):
        return [
            json.loads(row) for row in (self.directory / "events.jsonl").read_text().splitlines()
        ]

    def odom_input(self, obs_id, stamp, x=0.0, y=0.0, yaw_deg=0.0):
        raw = self.observation(obs_id)
        half_yaw = math.radians(yaw_deg) / 2
        raw.update(
            front_rx_ms=stamp,
            odom_rx_ms=stamp,
            imu_rx_ms=stamp,
            odom_pose=[x, y, 0.0, 0.0, 0.0, math.sin(half_yaw), math.cos(half_yaw)],
        )
        return raw

    def paired_observation(self, obs_id):
        self.translator.r2c_to_device(
            dict(id=obs_id, timestamp=time.time_ns() // 1_000_000, extensions={})
        )
        return json.loads((self.directory / "actions.jsonl").read_text().splitlines()[-1])[
            "observation"
        ]

    def test_signed_odometry_is_body_relative_and_paired_by_observation(self):
        t = time.time_ns() // 1_000_000 - 100
        start = self.odom_input(11, t, 5, 8, 90)
        start["odom_pose"][3:] = [1.02 * q for q in start["odom_pose"][3:]]
        self.translator.device_to_r2c(start)
        # World (-0.5, +1.5) from an origin facing world +Y is forward +1.5, left +0.5.
        self.translator.device_to_r2c(self.odom_input(12, t + 20, 4.5, 9.5, 0))
        self.translator.device_to_r2c(self.odom_input(13, t + 40, 5.5, 6.5, 180))
        row = self.paired_observation(12)
        self.assertEqual(row["odom_relative"]["reference_observation_id"], 11)
        for key, value in dict(forward_m=1.5, left_m=0.5, yaw_delta_deg=-90).items():
            self.assertAlmostEqual(row["odom_relative"][key], value, places=5)
        self.assertAlmostEqual(row["planar_displacement_m"], math.hypot(1.5, 0.5))
        html = (self.directory / "index.html").read_text()
        latest, paired = html.split("<h2>动作与对应观测</h2>")
        self.assertIn("前进 -1.500 m", latest)
        self.assertIn("左移 +0.500 m", paired)
        self.assertIn("偏航 -90.0°", paired)
        reverse = self.paired_observation(13)["odom_relative"]
        self.assertAlmostEqual(reverse["forward_m"], -1.5, places=5)
        self.assertAlmostEqual(reverse["left_m"], -0.5, places=5)
        self.assertAlmostEqual(reverse["yaw_delta_deg"], 90, places=5)
        self.assertIn("起始观测 #11", html)
        self.assertIn("±180°", html)
        self.assertIn("&lt;模拟&gt;", html)

    def test_wrapped_yaw_and_new_reference_on_time_or_connection_break(self):
        t = time.time_ns() // 1_000_000
        for obs_id, offset, yaw in [
            (20, 0, 179),
            (21, 20, -179),
            (22, 10, -179),
            (23, 30, 179),
            (24, 1030, 178),
            (25, 2031, 170),
        ]:
            with patch("time.time_ns", return_value=(t + offset) * 1_000_000):
                self.translator.device_to_r2c(self.odom_input(obs_id, t + offset, yaw_deg=yaw))
        for obs_id, origin, delta in [
            (21, 20, 2),
            (22, 22, 0),
            (23, 22, -2),
            (24, 22, -3),
            (25, 25, 0),
        ]:
            with self.subTest(obs_id=obs_id):
                metric = self.paired_observation(obs_id)["odom_relative"]
                self.assertEqual(metric["reference_observation_id"], origin)
                self.assertAlmostEqual(metric["yaw_delta_deg"], delta, places=5)
        raw = self.odom_input(26, t + 2040)
        raw["status_json"] = '{"connected":false}'
        self.translator.device_to_r2c(raw)
        self.assertIsNone(self.paired_observation(26)["odom_relative"])
        with patch("time.time_ns", return_value=(t + 2050) * 1_000_000):
            self.translator.device_to_r2c(self.odom_input(27, t + 2050, x=30))
        self.assertEqual(
            self.paired_observation(27)["odom_relative"]["reference_observation_id"], 27
        )

    def test_missing_frame_unusable_pose_or_timestamp_does_not_create_measurement(self):
        t = time.time_ns() // 1_000_000 - 100
        bad_frame = self.odom_input(30, t)
        del bad_frame["front_jpeg"]
        with self.assertLogs("cloudrobo_r2c.translators.device_translator", level="WARNING"):
            self.assertIsNone(self.translator.device_to_r2c(bad_frame))
        self.assertIsNone(self.paired_observation(30))
        invalid = self.odom_input(31, t + 10)
        invalid["odom_pose"][-1] = 2.0
        self.translator.device_to_r2c(invalid)
        nonfinite = self.odom_input(36, t + 15)
        nonfinite["odom_pose"][0] = math.nan
        self.translator.device_to_r2c(nonfinite)
        stale_attitude = self.odom_input(37, t + 17)
        stale_attitude["imu_rx_ms"] = t - 3000
        self.translator.device_to_r2c(stale_attitude)
        for obs_id, stamp in ((32, 0), (33, t - 3000)):
            self.translator.device_to_r2c(self.odom_input(obs_id, stamp))
        self.translator.device_to_r2c(self.odom_input(34, t + 20))
        self.translator.device_to_r2c(self.odom_input(35, t + 20, x=20))
        for obs_id in (31, 32, 33, 35, 36, 37):
            with self.subTest(obs_id=obs_id):
                row = self.paired_observation(obs_id)
                self.assertIsNone(row["odom_relative"])
                self.assertIsNone(row["planar_displacement_m"])
        self.assertEqual(
            self.paired_observation(34)["odom_relative"]["reference_observation_id"], 34
        )

    def test_frame_id_and_received_action_are_preserved(self):
        for i in (12, 25):
            raw = self.observation(i)
            obs = self.translator.device_to_r2c(raw)
            self.assertIs(
                json.loads(obs.extensions["genisom_l1_status"].ext_decode())["dry_run"], True
            )
            self.assertNotIn("dry_run", raw["status_json"])
            img = self.directory / f"frames/{i}.jpg"
            self.assertEqual(img.read_bytes(), obs.images.color["front"])
        points = np.array([[0.05 * i, -0.02, 0, 1] for i in range(8)], dtype="float32")
        extension = ExtensionValue.from_ndarray(points)
        step = dict(
            id=12, timestamp=time.time_ns() // 1_000_000, extensions={"vln_action": extension}
        )
        result = self.translator.r2c_to_device(step)
        self.assertIs(extension, step["extensions"]["vln_action"])
        np.testing.assert_array_equal(result["vln_action"], points)
        action = self.events()[-1]
        self.assertEqual(action["image"], "frames/12.jpg")
        self.assertEqual(action["raw"]["extensions"]["vln_action"]["dtype"], "FLOAT32")
        self.assertEqual(action["mapped"]["vln_action"], points.tolist())
        self.assertEqual(action["hardware_dispatch"], "skipped_dry_run")
        self.assertEqual(action["event"], "action_mapped")
        html = (self.directory / "index.html").read_text()
        self.assertIn("frames/25.jpg", html)
        self.assertIn("frames/12.jpg", html)
        self.assertIn("<polyline", html)
        self.assertIn("&lt;模拟&gt;", html)
        self.assertNotIn("<模拟>", html)
        self.translator.r2c_to_device(dict(step, id=33))
        self.assertIsNone(self.events()[-1]["image"])

    def test_skip_reject_and_session_status(self):
        with self.assertLogs("cloudrobo_r2c.translators.device_translator", level="WARNING"):
            self.assertIsNone(self.translator.device_to_r2c({}))
        self.assertEqual(self.events()[-1]["event"], "observation_skipped")
        bad = ExtensionValue(dtype="FLOAT32", shape=[32], data=b"broken")
        with self.assertRaises(ValueError):
            self.translator.r2c_to_device(dict(id=19, timestamp=1, extensions={"vln_action": bad}))
        self.assertEqual(self.events()[-1]["event"], "action_rejected")
        self.assertIn("decode_error", self.events()[-1]["raw"]["extensions"]["vln_action"])
        write_status(self.directory, "本次会话已结束")
        self.assertIn(json.dumps("本次会话已结束"), (self.directory / "status.js").read_text())

    def test_review_uses_recorded_feedback_and_neutral_horizon_axes(self):
        obs_id = 52
        self.translator.device_to_r2c(self.observation(obs_id))
        points = np.array([[-0.15, 0.02, 0.7, 0.4]] * 8, dtype="float32")
        self.translator.r2c_to_device(
            dict(
                id=obs_id,
                timestamp=time.time_ns() // 1_000_000,
                extensions={"vln_action": ExtensionValue.from_ndarray(points)},
            )
        )
        live = (self.directory / "index.html").read_text()
        self.assertIn("+ 第 2 列", live)
        self.assertNotIn("+x 前", live)
        log = self.directory / "actions.jsonl"
        before = log.read_bytes()
        output = self.directory / "review.html"
        self.assertEqual(
            main(["review", "--actions", str(log), "--output", str(output), str(obs_id)]), 0
        )
        html = output.read_text()
        self.assertEqual(html.count("Waypoint orientation must be a unit sine/cosine pair"), 1)
        self.assertIn("<code>half_angle</code> · 通过本地航点校验", html)
        for text in (
            "观测 #52",
            "观测编号匹配",
            "skipped_dry_run",
            "-0.15000",
            "0.80623",
            "超出容差",
            "full_angle",
            "half_angle",
        ):
            self.assertIn(text, html)
        self.assertNotIn("frames/", html)
        self.assertEqual(log.read_bytes(), before)

    def test_follow_xy_preview_requires_same_observation_and_fresh_reply(self):
        directory = self.directory / "follow"
        directory.mkdir()
        translator = self.make_translator(directory, follow_xy=True)
        stamp = time.time_ns() // 1_000_000
        points = [[0.04, 0, 0.96, 0.02]] + [[0.25, 0, 0, 0]] * 7
        path = ExtensionValue.from_ndarray(np.array(points, dtype="float32"))
        zero = ExtensionValue.from_ndarray(np.zeros((8, 4), dtype="float32"))

        def reply(obs_id, values, action_timestamp=stamp, reset=False):
            step = dict(id=obs_id, timestamp=action_timestamp, extensions={"vln_action": values})
            if reset:
                step["end_effector_states"] = {
                    "names": ["call_method", "reset_status"],
                    "position": [0, 0],
                }
            translator.r2c_to_device(step)
            return json.loads((directory / "actions.jsonl").read_text().splitlines()[-1])

        with patch("time.time_ns", return_value=(stamp + 150) * 1_000_000), self.assertLogs(
            "cloudrobo_r2c.robots.genisom.l1.evidence", level="INFO"
        ) as logs:
            translator.device_to_r2c(self.odom_input(61, stamp))
            good = reply(61, path)
            stale = reply(61, path, action_timestamp=stamp - 3000)
            unmatched = reply(62, path)
            empty = reply(61, zero)
            reset = reply(61, zero, reset=True)

        self.assertEqual(good["hardware_dispatch"], "skipped_dry_run")
        self.assertEqual(good["observation"]["id"], 61)
        self.assertEqual(good["image"], "frames/61.jpg")
        self.assertEqual(good["xy_preview"]["status"], "tracking")
        self.assertEqual(good["xy_preview"]["point"], 2)
        self.assertAlmostEqual(good["xy_preview"]["axes"][0], 0.10)
        self.assertEqual(good["xy_preview"]["axes"][1:], [0.0, 0.0])
        self.assertEqual(stale["xy_preview"]["status"], "rejected")
        self.assertEqual(unmatched["xy_preview"]["status"], "unpaired")
        self.assertEqual(empty["xy_preview"]["status"], "zero_path")
        self.assertEqual(reset["xy_preview"]["status"], "reset")
        self.assertTrue(any("XY_PREVIEW id=61 status=tracking" in line for line in logs.output))
        self.assertIn("XY 空运行复算", (directory / "index.html").read_text())

    def test_image_windows_preserve_first_and_paired_images_and_labels(self):
        t = self.translator
        t._recent_images.count = 2
        t._sample_images.count = 1
        t._action_images.count = 1
        command = dict(timestamp=time.time_ns() // 1_000_000, extensions={})
        for obs_id in range(10, 18):
            t.device_to_r2c(self.observation(obs_id))
            if obs_id in (11, 12, 13):
                t.r2c_to_device(dict(command, id=obs_id))
        frames = {p.name for p in (self.directory / "frames").glob("*.jpg")}
        self.assertEqual(frames, {"10.jpg", "11.jpg", "13.jpg", "16.jpg", "17.jpg"})
        self.assertEqual(
            json.loads((self.directory / "first-observation.json").read_text())["id"], 10
        )
        self.assertEqual(json.loads((self.directory / "first-action.json").read_text())["id"], 11)
        rows = [
            json.loads(line) for line in (self.directory / "actions.jsonl").read_text().splitlines()
        ]
        self.assertEqual([r["observation"]["id"] for r in rows], [11, 12, 13])
        self.assertEqual(sum(e["event"] == "observation_assembled" for e in self.events()), 1)

    def test_rotation_keeps_three_archives_and_final_page_flushes(self):
        journal = _Journal(self.directory / "probe.jsonl", 6)
        for i in range(9):
            journal.append(f'"{i}"\n'.encode())
        for i in range(4):
            suffix = "" if i == 0 else f".{i}"
            self.assertEqual(
                (self.directory / ("probe.jsonl" + suffix)).read_text(), f'"{8 - i}"\n'
            )
        self.assertFalse((self.directory / "probe.jsonl.4").exists())
        with patch("cloudrobo_r2c.robots.genisom.l1.evidence.PAGE_PERIOD_S", 0.05):
            self.translator.device_to_r2c(self.observation(20))
            self.translator.device_to_r2c(self.observation(21))
            self.translator.device_to_r2c(self.observation(22))
            self.assertNotIn("frames/22.jpg", (self.directory / "index.html").read_text())
            deadline = time.monotonic() + 1
            while "frames/22.jpg" not in (self.directory / "index.html").read_text():
                self.assertLess(time.monotonic(), deadline, "The final page update was lost")
                time.sleep(0.01)

    def test_flash_named_inputs_reset_ack_and_named_waypoints_through_sdk(self):
        fields = ["call_method", "id", "task_id"]
        model = ConfigurableModelTranslator(
            {
                "r2c_to_model": {
                    "mappings": [
                        dict(target=k, source="end_effector_states.position", source_name_ref=k)
                        for k in fields
                    ]
                }
            }
        )

        def observe(obs_id):
            observation = self.translator.device_to_r2c(self.observation(obs_id))
            wire = Observations.from_protobuf(observation.to_protobuf().SerializeToString())
            self.assertEqual(wire.end_effector_states.names, fields)
            return model.r2c_to_model_input(wire)

        def reply(obs_id, mode, status, names, positions):
            action = Actions.from_dict(
                dict(
                    id=obs_id,
                    timestamp=time.time_ns() // 1_000_000,
                    end_effector_states=dict(
                        names=["call_method", "reset_status"], position=[[mode, status]]
                    ),
                    joint_states=dict(names=names, position=[positions]),
                )
            )
            restored = Actions.from_protobuf(action.to_protobuf().SerializeToString())
            return self.translator.r2c_to_device(
                SyncRobotClient._extract_action_step(None, restored, 0)
            )

        self.assertEqual(observe(78), dict(call_method=0, id=12343, task_id=10))
        names = [f"{axis}{i}" for i in range(8) for axis in ("x", "y", "yaw_sin", "yaw_cos")]
        reply(123456, 0, 0, names, [0.0] * 32)
        reply(78, 0, 1, names, [0.0] * 32)
        self.assertEqual(observe(79)["call_method"], 0)
        self.assertTrue(reply(79, 0, 0, names, [0.0] * 32)["flash_reset_ack"])
        self.assertEqual(observe(80), dict(call_method=1, id=12343, task_id=10))
        points = [component for i in range(8) for component in (i / 8, 0, 0, 1)]
        self.assertEqual(reply(80, 1, 0, names[::-1], points[::-1])["vln_action"], points)
        self.assertNotIn("vln_action", reply(80, 1, 0, ["some_joint"], [1.0]))

    def test_reset_model_cli_starts_second_handshake_and_rejects_old_ack(self):
        directory = self.directory / "cloud-dry-run"
        directory.mkdir()
        translator = self.make_translator(directory, local_model_reset=True)

        def observe(obs_id):
            raw = self.observation(obs_id)
            msg = translator.device_to_r2c(raw)
            wire = Observations.from_protobuf(msg.to_protobuf().SerializeToString())
            self.assertEqual(wire.id, obs_id)
            self.assertEqual(wire.images.color["front"], raw["front_jpeg"])
            self.assertEqual(wire.images.color["image"], raw["front_jpeg"])
            self.assertEqual(list(wire.localization.odom_pose), raw["odom_pose"])
            fields = dict(
                zip(wire.end_effector_states.names, wire.end_effector_states.position, strict=True)
            )
            self.assertEqual(fields["task_id"], raw["task_id"])
            return fields["call_method"], fields["id"]

        def acknowledge(obs_id):
            action = Actions.from_dict(
                dict(
                    id=obs_id,
                    timestamp=time.time_ns() // 1_000_000,
                    end_effector_states=dict(
                        names=["call_method", "reset_status"], position=[[0, 0]]
                    ),
                )
            )
            wire = Actions.from_protobuf(action.to_protobuf().SerializeToString())
            translator.r2c_to_device(SyncRobotClient._extract_action_step(None, wire, 0))

        with self.assertRaises(ValueError):
            evidence.queue_model_reset(directory)
        method, first_session = observe(70)
        self.assertEqual(method, 0)
        acknowledge(70)
        self.assertEqual(observe(71), (1, first_session))
        self.assertEqual(main(["reset-model", "--session", str(directory)]), 0)
        with self.assertRaises(ValueError):
            evidence.queue_model_reset(directory)
        method, second_session = observe(72)
        self.assertEqual(method, 0)
        self.assertNotEqual(second_session, first_session)
        self.assertEqual(int(second_session), second_session)
        self.assertTrue(0 < second_session < 2**24)
        acknowledge(70)
        self.assertEqual(observe(73), (0, second_session))
        acknowledge(73)
        self.assertEqual(observe(74), (1, second_session))
        events = [
            json.loads(line) for line in (directory / "events.jsonl").read_text().splitlines()
        ]
        self.assertEqual(sum(row["event"] == "flash_model_reset_prepared" for row in events), 1)
        actions = [
            json.loads(line) for line in (directory / "actions.jsonl").read_text().splitlines()
        ]
        self.assertEqual([row["hardware_dispatch"] for row in actions], ["skipped_dry_run"] * 3)

    def test_reset_model_requires_explicit_dry_run_opt_in(self):
        self.translator.device_to_r2c(self.observation(81))
        with self.assertRaises(ValueError):
            evidence.queue_model_reset(self.directory)
        directory = self.directory / "execution-mode"
        directory.mkdir()
        translator = self.make_translator(directory, dry_run=False, local_model_reset=True)
        translator.device_to_r2c(self.observation(82))
        with self.assertRaises(ValueError):
            evidence.queue_model_reset(directory)


if __name__ == "__main__":
    unittest.main()
