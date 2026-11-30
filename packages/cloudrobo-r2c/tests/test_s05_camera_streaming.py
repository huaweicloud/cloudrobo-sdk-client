"""Tests for S05 adapter camera-streaming (ICameraFrameSource) support."""

from __future__ import annotations

import inspect

import numpy as np

from cloudrobo_r2c.core.interfaces import ICameraFrameSource
from cloudrobo_r2c.robots.s05_hardware_adapter import S05HardwareAdapter


def _bgr_frame() -> np.ndarray:
    frame = np.zeros((4, 4, 3), dtype=np.uint8)
    frame[..., 0] = 30
    frame[..., 1] = 20
    frame[..., 2] = 10
    return frame


class FakeFrames:
    def __init__(self, color):
        self._color = color

    def get_color_frame(self):
        return self._color


class FakeColorFrame:
    def __init__(self, data):
        self._data = data

    def get_data(self):
        return self._data


class FakePipeline:
    def __init__(self, frame=None, fail=False):
        self.frame = _bgr_frame() if frame is None else frame
        self.fail = fail
        self.calls = 0
        self.stopped = False

    def wait_for_frames(self, timeout_ms=5000):
        self.calls += 1
        if self.fail:
            raise RuntimeError("capture failed")
        return FakeFrames(FakeColorFrame(self.frame))

    def stop(self):
        self.stopped = True


class FakeRobot:
    def HRIF_ReadActPos(self, group, index, result):
        result.extend([0.0] * 12)
        return 0


def make_adapter(pipeline=None, dry_run=False, fps=0.001):
    adapter = S05HardwareAdapter(
        config={"dry_run": dry_run, "camera_streaming_fps": fps}
    )
    adapter._connected = True
    adapter._pipeline = pipeline
    adapter._rbt = FakeRobot()
    return adapter


def test_adapter_implements_camera_frame_source():
    adapter = make_adapter()

    assert isinstance(adapter, ICameraFrameSource)
    assert list(inspect.signature(adapter.get_latest_frame).parameters) == ["camera_id"]
    assert list(inspect.signature(adapter.get_latest_timestamp).parameters) == [
        "camera_id"
    ]


def test_observation_fills_slot_with_bgr_copy():
    pipeline = FakePipeline()
    adapter = make_adapter(pipeline)

    adapter.get_observation()

    frame = adapter.get_latest_frame("camera_image")
    assert frame is not None
    assert frame[0, 0].tolist() == [30, 20, 10]
    assert adapter.get_latest_timestamp("camera_image") > 0.0

    frame[0, 0] = [0, 0, 0]
    assert adapter.get_latest_frame("camera_image")[0, 0].tolist() == [30, 20, 10]
    assert pipeline.calls == 1


def test_blank_frames_are_not_published():
    adapter = make_adapter(FakePipeline(frame=np.zeros((4, 4, 3), dtype=np.uint8)))

    adapter.get_observation()

    assert adapter.get_latest_frame("camera_image") is None
    assert adapter.get_latest_timestamp("camera_image") == 0.0


def test_lazy_refresh_without_observation():
    pipeline = FakePipeline()
    adapter = make_adapter(pipeline, fps=1000)

    frame = adapter.get_latest_frame("camera_image")

    assert frame is not None
    assert pipeline.calls == 1


def test_fresh_frame_does_not_refresh():
    pipeline = FakePipeline()
    adapter = make_adapter(pipeline)

    adapter.get_observation()
    calls = pipeline.calls
    for _ in range(5):
        adapter.get_latest_frame("camera_image")

    assert pipeline.calls == calls


def test_stale_frame_triggers_refresh():
    pipeline = FakePipeline()
    adapter = make_adapter(pipeline)

    adapter.get_observation()
    adapter._latest_frame_ts["camera_image"] = 0.0

    frame = adapter.get_latest_frame("camera_image")

    assert frame is not None
    assert pipeline.calls == 2


def test_pipeline_failure_is_swallowed():
    adapter = make_adapter(FakePipeline(fail=True), fps=1000)

    obs = adapter.get_observation()

    assert obs["camera_image"].shape == (480, 640, 3)
    assert adapter.get_latest_frame("camera_image") is None


def test_disconnect_clears_slots():
    pipeline = FakePipeline()
    adapter = make_adapter(pipeline)

    adapter.get_observation()
    assert adapter.get_latest_frame("camera_image") is not None

    adapter.disconnect()

    assert pipeline.stopped
    assert adapter.get_latest_frame("camera_image") is None


def test_without_pipeline_returns_none():
    adapter = make_adapter(pipeline=None)

    assert adapter.get_latest_frame("camera_image") is None


def test_dry_run_does_not_publish_dummy_frame():
    adapter = make_adapter(pipeline=None, dry_run=True)

    obs = adapter.get_observation()

    assert obs["camera_image"].shape == (480, 640, 3)
    assert adapter.get_latest_frame("camera_image") is None