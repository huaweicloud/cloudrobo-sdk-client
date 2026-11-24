"""Tests for Moz1 adapter camera-streaming (ICameraFrameSource) support."""

from __future__ import annotations

import inspect

import numpy as np
import pytest

from cloudrobo_r2c.core.interfaces import ICameraFrameSource
from cloudrobo_r2c.robots import moz1_hardware_adapter as moz1_module


def _rgb_frame() -> np.ndarray:
    frame = np.zeros((4, 4, 3), dtype=np.uint8)
    frame[..., 0] = 10
    frame[..., 1] = 20
    frame[..., 2] = 30
    return frame


class FakeDriver:
    def __init__(self, frames=None, fail=False):
        self.frames = (
            {"cam_high": _rgb_frame()} if frames is None else frames
        )
        self.fail = fail
        self.calls = 0
        self.disconnected = False

    def capture_observation(self):
        self.calls += 1
        if self.fail:
            raise RuntimeError("capture failed")
        obs = {
            "leftarm_state_joint_pos": np.zeros(7),
            "rightarm_state_joint_pos": np.zeros(7),
            "leftarm_gripper_state_pos": 0.1,
            "rightarm_gripper_state_pos": 0.2,
        }
        for key, frame in self.frames.items():
            obs[key] = frame
        return obs

    def disconnect(self):
        self.disconnected = True


def make_adapter(monkeypatch, driver=None, camera_mode="on", fps=0.001):
    monkeypatch.setattr(moz1_module, "MOZ1Robot", object())
    adapter = moz1_module.Moz1HardwareAdapter(
        config={"camera_mode": camera_mode, "camera_streaming_fps": fps}
    )
    adapter._driver = driver if driver is not None else FakeDriver()
    adapter._connected = True
    return adapter


def test_adapter_implements_camera_frame_source(monkeypatch):
    adapter = make_adapter(monkeypatch)

    assert isinstance(adapter, ICameraFrameSource)
    assert list(inspect.signature(adapter.get_latest_frame).parameters) == ["camera_id"]
    assert list(inspect.signature(adapter.get_latest_timestamp).parameters) == [
        "camera_id"
    ]


def test_observation_fills_slot_with_bgr_copy(monkeypatch):
    driver = FakeDriver()
    adapter = make_adapter(monkeypatch, driver)

    adapter.get_observation()

    frame = adapter.get_latest_frame("cam_high")
    assert frame is not None
    assert frame[0, 0].tolist() == [30, 20, 10]
    assert adapter.get_latest_timestamp("cam_high") > 0.0

    frame[0, 0] = [0, 0, 0]
    assert adapter.get_latest_frame("cam_high")[0, 0].tolist() == [30, 20, 10]
    assert driver.calls == 1


def test_blank_frames_are_not_published(monkeypatch):
    driver = FakeDriver(frames={"cam_high": np.zeros((4, 4, 3), dtype=np.uint8)})
    adapter = make_adapter(monkeypatch, driver)

    adapter.get_observation()

    assert adapter.get_latest_frame("cam_high") is None
    assert adapter.get_latest_timestamp("cam_high") == 0.0


def test_lazy_refresh_without_observation(monkeypatch):
    driver = FakeDriver()
    adapter = make_adapter(monkeypatch, driver, fps=1000)

    frame = adapter.get_latest_frame("cam_high")

    assert frame is not None
    assert frame[0, 0].tolist() == [30, 20, 10]
    assert driver.calls == 1


def test_fresh_frame_does_not_refresh(monkeypatch):
    driver = FakeDriver()
    adapter = make_adapter(monkeypatch, driver)

    adapter.get_observation()
    calls = driver.calls
    for _ in range(5):
        adapter.get_latest_frame("cam_high")

    assert driver.calls == calls


def test_stale_frame_triggers_refresh(monkeypatch):
    driver = FakeDriver()
    adapter = make_adapter(monkeypatch, driver)

    adapter.get_observation()
    adapter._latest_frame_ts["cam_high"] = 0.0

    frame = adapter.get_latest_frame("cam_high")

    assert frame is not None
    assert driver.calls == 2


def test_camera_mode_off_skips_refresh(monkeypatch):
    driver = FakeDriver()
    adapter = make_adapter(monkeypatch, driver, camera_mode="off")

    assert adapter.get_latest_frame("cam_high") is None
    assert driver.calls == 0


def test_capture_failure_is_swallowed(monkeypatch):
    driver = FakeDriver(fail=True)
    adapter = make_adapter(monkeypatch, driver, fps=1000)

    assert adapter.get_observation() == {}
    assert adapter.get_latest_frame("cam_high") is None


def test_disconnect_clears_slots(monkeypatch):
    driver = FakeDriver()
    adapter = make_adapter(monkeypatch, driver)

    adapter.get_observation()
    assert adapter.get_latest_frame("cam_high") is not None

    adapter.disconnect()

    assert driver.disconnected
    assert adapter.get_latest_frame("cam_high") is None