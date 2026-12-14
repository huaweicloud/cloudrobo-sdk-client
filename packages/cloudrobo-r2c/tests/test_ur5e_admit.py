"""Offline checks for the isolated UR5e entry point."""

import time
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")
pytest.importorskip("zenoh")
pytest.importorskip("cv2")

from cloudrobo_r2c import cloudroboclient_admit as admit
from cloudrobo_r2c.common.models.wrappers.action import Actions
from cloudrobo_r2c.common.models.wrappers.common import ExtensionValue
from cloudrobo_r2c.common.models.wrappers.observations import Observations
from cloudrobo_r2c.robots.robot_factory import AdapterRegistry
from cloudrobo_r2c.robots.ur5e.realsense_camera import RealSenseCamera
from cloudrobo_r2c.robots.ur5e.sync_client_admit import MinimalInferSyncRobotClient
from cloudrobo_r2c.robots.ur5e.ur5e_adapter_admit import (
    UR5eHardwareAdapter,
    _MinimalDDPGRunner,
)

CONFIG = "config/robot_ur5e_config_admit.yaml"


def test_inference_observation_and_stop():
    config = admit.load_yaml(admit.resolve_config_path(CONFIG))
    config["hardware"]["config"]["ddpg"]["enabled"] = False
    before = AdapterRegistry.available_types()
    session = Mock(_hb_loop=None)
    client = admit.build_sync_robot_client(robot_config=config, session=session)
    assert isinstance(client, MinimalInferSyncRobotClient)
    assert isinstance(client.hardware_adapter, UR5eHardwareAdapter)
    assert client.hardware_adapter._ddpg_enabled
    assert not config["hardware"]["config"]["ddpg"]["enabled"]
    assert AdapterRegistry.available_types() == before
    session.start_heartbeats.assert_called_once()
    observation = client.translator.device_to_r2c(
        {
            "pose": np.zeros(6, dtype=np.float32),
            "ft_seq": np.zeros((97, 6), dtype=np.float32),
            "speed": np.zeros(6, dtype=np.float32),
            "img": np.zeros((96, 128), dtype=np.uint8),
        }
    )
    assert observation.extensions["type"].ext_decode() == "infer"
    assert observation.extensions["request_id"].ext_decode() == observation.id
    client._action_queue.put(object())
    client.hardware_adapter.inference_complete = lambda: True
    client._after_hardware_tick()
    assert client._stop_requested.is_set()
    assert client._action_queue.empty()


def test_bundle_and_cleanup(monkeypatch, tmp_path):
    # Only the network and hardware boundaries are fake. Exercise the actual
    # --bundle password check, config loader and R2CSession cleanup.
    bundle = tmp_path / "offline.zip"
    with ZipFile(bundle, "w") as z:
        z.writestr("device_info.json", '{"account_id":"offline","robot_id":"unit"}')
        z.writestr("zenoh.json", '{"connect":{"endpoints":["tls/localhost:7447"]}}')
        for name in ("ca.pem", "server_cert.pem", "server_key.pem"):
            z.writestr(name, "placeholder")

    transport = Mock()
    monkeypatch.setattr("cloudrobo_r2c.client.client.ZenohTransport", lambda: transport)
    hardware = Mock()
    for name in ("connect", "disconnect"):
        monkeypatch.setattr(UR5eHardwareAdapter, name, getattr(hardware, name))
    for name in ("start", "stop"):
        monkeypatch.setattr(MinimalInferSyncRobotClient, name, getattr(hardware, name))
    admit.main(["--robot-config", CONFIG, "--bundle", str(bundle)])
    config = transport.connect.call_args.args[0]
    assert (config.project_id, config.device_id) == ("offline", "unit")
    assert [c[0] for c in hardware.mock_calls] == ["connect", "start", "stop", "disconnect"]
    transport.close.assert_called_once()
    assert not Path(config.authentication.credential_path).exists()


def test_failed_sensor_start_releases_resources(monkeypatch):
    from cloudrobo_r2c.robots.ur5e import ur5e_adapter_admit as module

    base = module._StandardUR5eHardwareAdapter
    monkeypatch.setattr(base, "connect", Mock())
    disconnect = Mock()
    monkeypatch.setattr(base, "disconnect", disconnect)
    runner = Mock()
    runner.start_local_admittance.side_effect = RuntimeError("sensor offline")
    monkeypatch.setattr(module, "_MinimalDDPGRunner", Mock(return_value=runner))
    adapter = UR5eHardwareAdapter(config={"ddpg": {"enabled": True}})
    with pytest.raises(RuntimeError, match="sensor offline"):
        adapter.connect()
    runner.stop_local_admittance.assert_called_once()
    disconnect.assert_called_once()


def test_realsense_frame_freshness_after_reset():
    # Exercise the shared camera's timestamping code without opening a device.
    camera = RealSenseCamera(name="wrist")
    frame = np.full((480, 640, 3), 42, dtype=np.uint8)
    camera._pipeline = Mock()

    def one_frame(**kwargs):
        camera._running = False
        frames = Mock()
        frames.get_color_frame.return_value.get_data.return_value = frame
        return frames

    camera._pipeline.wait_for_frames.side_effect = one_frame
    adapter = UR5eHardwareAdapter(config={})
    adapter._cameras.append(camera)
    runner = _MinimalDDPGRunner(adapter=adapter, config={})
    runner._reset_episode(move_to_origin=False)
    camera._running = True
    camera._capture_loop()
    image = runner._camera_image()
    assert image.shape == (96, 128)
    assert np.all(image == 42)
    with pytest.raises(RuntimeError, match="new frame"):
        runner._camera_image()
    runner._reset_episode(move_to_origin=False)
    with pytest.raises(RuntimeError, match="fresh frame after reset"):
        runner._camera_image()
    camera._latest_timestamp = time.monotonic() - runner.observation_timeout - 1
    with pytest.raises(RuntimeError, match="frame is stale"):
        runner._camera_image()


def test_observation_action_protobuf_roundtrip(monkeypatch):
    pytest.importorskip("cloudrobo_r2c.common.models.generated.action_pb2")
    from cloudrobo_r2c.client import R2CSession

    config = admit.load_yaml(admit.resolve_config_path(CONFIG))
    config["runtime"]["heartbeat"]["enabled"] = False
    transport = Mock()
    session = R2CSession(transport=transport, client_id="cli", project_id="p", device_id="r")
    client = admit.build_sync_robot_client(robot_config=config, session=session)
    hardware = client.hardware_adapter
    runner = _MinimalDDPGRunner(adapter=hardware, config=hardware.config["ddpg"])
    hardware._ddpg_runner = runner
    hardware._connected = True
    hardware._robot = Mock(is_healthy=True)
    hardware._robot.get_state.return_value = {"eef_pose": runner._episode_origin}
    camera = Mock()
    camera.name = "wrist"
    camera.get_latest_frame.return_value = np.zeros((480, 640, 3), dtype=np.uint8)
    camera.get_latest_timestamp.side_effect = time.monotonic
    hardware._cameras.append(camera)
    monkeypatch.setattr(runner, "_force_sample", lambda: np.zeros(6))
    executed = Mock(return_value=(False, False))
    monkeypatch.setattr(runner, "_execute_action", executed)
    client._subscribe_actions()
    topic, on_action = transport.subscribe.call_args.args
    assert topic == "p/r/inference/actions"
    client._publish_latest_observation()
    transport.publish.assert_not_called()  # YAML skips the first observation.
    client._publish_latest_observation()
    topic, payload = transport.publish.call_args.args
    assert topic == "p/r/inference/observations"
    obs = Observations.from_protobuf(payload)
    assert obs.extensions["request_id"].ext_decode() == obs.id
    assert obs.extensions["ft_seq"].ext_decode().shape == (97, 6)
    assert obs.extensions["img"].ext_decode().shape == (96, 128)
    assert obs.images.color["front"].startswith(bytes.fromhex("ffd8"))
    reply = Actions(
        timestamp=obs.timestamp,
        id=obs.id,
        extensions={
            "type": ExtensionValue.from_string("action"),
            "request_id": obs.extensions["request_id"],
            "action": ExtensionValue.from_ndarray(np.array([0.25], dtype=np.float32)),
        },
    )
    on_action(reply.serialize())
    assert client._apply_one_action_step()
    executed.assert_called_once()
    np.testing.assert_allclose(executed.call_args.args[0], [0.25])


@pytest.mark.parametrize("hardware_type", ["dummy", "ur5e_rtde"])
def test_standard_hardware_stays_on_standard_client(monkeypatch, hardware_type):
    config = {"hardware": {"type": hardware_type}, "runtime": {"minimal_infer": False}}
    session = Mock()
    build = Mock()
    monkeypatch.setattr(admit.edge, "build_sync_robot_client", build)
    assert admit.build_sync_robot_client(robot_config=config, session=session) is build.return_value
    build.assert_called_once_with(robot_config=config, session=session, hardware_class=None)


def test_disabled_minimal_infer_does_not_connect(monkeypatch):
    config = admit.load_yaml(admit.resolve_config_path(CONFIG))
    config["runtime"]["minimal_infer"] = False
    monkeypatch.setattr(admit, "load_yaml", lambda path: config)
    connect = Mock()
    monkeypatch.setattr(admit.edge, "build_session", connect)
    with pytest.raises(SystemExit, match="runtime.minimal_infer"):
        admit.main(["--robot-config", CONFIG, "--bundle", "offline.zip"])
    connect.assert_not_called()


def test_invalid_control_parameters_rejected_before_hardware(monkeypatch):
    from cloudrobo_r2c.robots.ur5e import ur5e_adapter_admit as module

    connect = Mock()
    monkeypatch.setattr(module._StandardUR5eHardwareAdapter, "connect", connect)
    adapter = UR5eHardwareAdapter(config={"ddpg": {"enabled": True, "force_timeout": -1}})
    with pytest.raises(ValueError, match="force_timeout"):
        adapter.connect()
    connect.assert_not_called()


def test_graceful_stop_releases_keyboard_and_control_thread():
    client = MinimalInferSyncRobotClient(
        session=Mock(), hardware_adapter=Mock(), translator=Mock()
    )
    keyboard, worker = Mock(), Mock()
    client._keyboard_controller = keyboard
    client._control_thread = worker
    client._running.set()
    client._request_graceful_stop()
    client.stop()
    client.stop()
    worker.join.assert_called_once()
    keyboard.stop.assert_called_once()
