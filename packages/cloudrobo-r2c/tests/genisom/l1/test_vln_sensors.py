"""Exercise the device observation path using a synthetic video frame and L1 packets."""

import json
import threading
import time
import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

import av
import cv2
import numpy as np
from cloudrobo_r2c.cloudroboclient import load_yaml
from cloudrobo_r2c.common.models import Observations
from cloudrobo_r2c.core.interfaces import ICameraFrameSource
from cloudrobo_r2c.robots.genisom.l1 import CONFIG_DIR
from cloudrobo_r2c.robots.genisom.l1.adapter import GenisomL1Adapter
from cloudrobo_r2c.robots.genisom.l1.sensors import CameraFrame, NavigationSensors
from cloudrobo_r2c.robots.genisom.l1.udp_backend import DirectUDP
from cloudrobo_r2c.translators.translator_factory import DeviceTranslatorFactory

CONFIG = CONFIG_DIR / "genisom_l1_vln.yaml"


class SensorTests(unittest.TestCase):
    def setUp(self):
        self.config = load_yaml(CONFIG)
        self.device_config = self.config["hardware"]["config"]
        self.device_config["host"] = "127.0.0.1"
        self.device_config["navigation_sensors"]["rtsp_url"] = "rtsp://127.0.0.1/example"
        self.sensors = NavigationSensors(self.device_config["navigation_sensors"])
        self.translator = DeviceTranslatorFactory.create_device_translator(self.config)

    def test_packets_to_sdk_observation(self):
        udp_socket = Mock()
        udp = DirectUDP(
            udp_socket,
            SimpleNamespace(
                host="127.0.0.1",
                send_port=8081,
                allow_motion=False,
                allow_special=False,
                allow_full_input=False,
            ),
        )
        leg = {
            f"leg_{joint}_joint{suffix}": [0] * 4
            for joint in ("abad", "hip", "knee")
            for suffix in ("", "_vel", "_torque")
        }
        packets = [
            {
                "type": "imu_info",
                "quat": [0.5, 0.5, -0.5, 0.5],
                "rpy": [0] * 3,
                "acc": [0] * 3,
                "gyro": [0] * 3,
            },
            {"type": "feedback", "function": "remote", "control_mode": "stay"},
            {"type": "leg_joint_info", "leg_joint_info": leg},
            {"type": "odom_info", "position": [1, 2, 3], "v_body": [0] * 3, "v_world": [0] * 3},
        ]
        for packet in packets:
            udp_socket.recvfrom.return_value = (json.dumps(packet).encode(), ("127.0.0.1", 8081))
            udp.receive()
        state = udp.status(time.monotonic())
        frame = np.full((16, 32, 3), (0, 0, 255), np.uint8)
        _, encoded = cv2.imencode(".jpg", frame)
        sample = CameraFrame(
            frame, encoded.tobytes(), time.monotonic(), time.time_ns() // 1_000_000
        )
        adapter = GenisomL1Adapter(self.device_config)
        adapter.backend = Mock()
        adapter.backend.request.side_effect = lambda op: dict(state)
        with patch.object(adapter.sensors.camera, "start"), patch.object(
            adapter.sensors.camera, "latest", return_value=sample
        ):
            adapter.connect()
            self.addCleanup(adapter.disconnect)
            raw = adapter.get_observation()
            model = self.translator.device_to_r2c(raw)
            observation = Observations.from_protobuf(model.to_protobuf().SerializeToString())
            self.assertEqual(observation.id, raw["vln_observation_id"])
            reference = adapter.sensors.reference(observation.id)
            self.assertEqual(tuple(observation.localization.odom_pose), reference.pose)
            self.assertEqual(reference.pose, (1, 2, 3, 0.5, -0.5, 0.5, 0.5))
            self.assertEqual(observation.images.color["front"], sample.jpeg)
            # Live skill diagnostic: Image path 'images.color.image' not found
            # in observation for img_key 'observation.image': missing key 'image'.
            self.assertIn("image", observation.images.color)
            self.assertEqual(observation.images.color["image"], observation.images.color["front"])
            decoded = cv2.imdecode(
                np.frombuffer(observation.images.color["image"], np.uint8), cv2.IMREAD_COLOR
            )
            self.assertEqual(decoded.shape, frame.shape)
            np.testing.assert_array_equal(
                observation.extensions["robot_pos_world"].ext_decode(), [1, 2]
            )
            self.assertEqual(observation.extensions["task_id"].ext_decode(), 10)
            self.assertEqual(observation.extensions["env_id"].ext_decode(), adapter.sensors.env_id)
            self.assertEqual(adapter.sensors.env_id, adapter.get_observation()["env_id"])
            self.assertEqual(
                reference.monotonic_s,
                min(sample.monotonic_s, state["odom_rx_mono"], state["imu_rx_mono"]),
            )
            for field in ("front_rx_ms", "odom_rx_ms", "imu_rx_ms"):
                self.assertEqual(observation.extensions[field].ext_decode(), raw[field])
            self.assertIsInstance(adapter, ICameraFrameSource)
            preview = adapter.get_latest_frame("front")
            preview[:] = 0
            self.assertTrue(np.any(adapter.get_latest_frame("front")))
            self.assertIsNone(adapter.get_latest_frame("rear"))
            self.assertEqual(adapter.get_latest_timestamp("front"), sample.monotonic_s)
            self.assertNotIn("front_jpeg", json.loads(raw["status_json"]))

    def test_incomplete_and_misaligned_samples_skip_publication(self):
        state = dict(
            connected=True,
            position=[0, 0, 0],
            quaternion_xyzw=[0, 0, 0, 1],
            odom_rx_mono=50,
            imu_rx_mono=50,
            odom_rx_ms=50000,
            imu_rx_ms=50000,
        )
        sample = CameraFrame(None, b"frame", 50, 50000)
        with patch("cloudrobo_r2c.robots.genisom.l1.sensors.time.monotonic", return_value=50.1):
            self.assertEqual(self.sensors.observation_fields(state), {})
            with patch.object(self.sensors.camera, "latest", return_value=sample):
                for bad in (
                    {"imu_rx_mono": 49.8},
                    {"odom_rx_mono": 49},
                    {"imu_rx_mono": 50.2},
                    {"quaternion_xyzw": [0] * 4},
                    {"connected": False},
                    {"position": [1, 2]},
                ):
                    fields = self.sensors.observation_fields({**state, **bad})
                    self.assertEqual(fields, {}, bad)
                    with self.assertLogs(
                        "cloudrobo_r2c.translators.device_translator", level="WARNING"
                    ):
                        self.assertIsNone(self.translator.device_to_r2c(fields))
                first = self.sensors.observation_fields(state)["vln_observation_id"]
                self.assertIsNotNone(self.sensors.reference(first))
                self.sensors.current_pose({"connected": False})
                self.assertIsNone(self.sensors.reference(first))
            with patch.object(
                self.sensors.camera, "latest", return_value=CameraFrame(None, b"x", 49.8, 49800)
            ):
                self.assertEqual(self.sensors.observation_fields(state), {})

    def test_video_decoder_to_jpeg_without_network(self):
        original = np.full((120, 240, 3), (24, 63, 190), dtype=np.uint8)
        source = av.VideoFrame.from_ndarray(original, format="bgr24")
        buffer = BytesIO()
        with av.open(buffer, mode="w", format="mp4") as encoder:
            track = encoder.add_stream("libx264", rate=10)
            track.width, track.height, track.pix_fmt = 240, 120, "yuv420p"
            for packet in (*track.encode(source), *track.encode()):
                encoder.mux(packet)
        buffer.seek(0)
        decoder = av.open(buffer, format="mp4")
        self.addCleanup(decoder.close)
        release = threading.Event()

        def frames(video):
            self.assertEqual(video, 0)
            yield from decoder.decode(video=0)
            release.wait(2)

        stream = Mock()
        stream.decode = frames
        camera = NavigationSensors(
            {"rtsp_url": "rtsp://127.0.0.1/example", "image_width": 64}
        ).camera
        with patch("av.open") as open_stream:
            open_stream.return_value.__enter__.return_value = stream
            camera.start()
            try:
                deadline = time.monotonic() + 2
                while camera.latest() is None and time.monotonic() < deadline:
                    time.sleep(0.005)
                sample = camera.latest()
                self.assertIsNotNone(sample)
                decoded = cv2.imdecode(np.frombuffer(sample.jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
                self.assertEqual(decoded.shape, (224, 224, 3))
                self.assertEqual(sample.bgr.shape, (32, 64, 3))
                np.testing.assert_allclose(decoded[0, 0], original[0, 0], atol=6)
                self.assertGreater(sample.epoch_ms, 0)
                open_stream.assert_called_once()
            finally:
                release.set()
                camera.close()
            self.assertIsNone(camera.latest())


if __name__ == "__main__":
    unittest.main()
