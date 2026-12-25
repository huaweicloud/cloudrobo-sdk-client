"""Regression tests for camera streaming bitrate/framerate caps.

LiveKit 的 ``TrackPublishOptions.simulcast`` 是 optional 字段：不显式设置
时 livekit-ffi 会回退到 Rust 默认值 ``true``，自动追加 low/mid simulcast
层。此时 ``video_encoding.max_bitrate`` 只约束最高层，整路码率是各层
之和，导致 ``camera_streaming.max_bitrate`` 看起来不生效。
"""

from __future__ import annotations

from cloudrobo_r2c.camera import stream_publisher
from cloudrobo_r2c.camera.camera_capture import CameraCapture
from cloudrobo_r2c.camera.camera_manager import CameraManager


class _FakeVideoEncoding:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class _FakeTrackPublishOptions:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class _FakeTrackSource:
    SOURCE_CAMERA = "SOURCE_CAMERA"


class _FakeRtc:
    VideoEncoding = _FakeVideoEncoding
    TrackPublishOptions = _FakeTrackPublishOptions
    TrackSource = _FakeTrackSource


def test_publish_options_use_single_layer_and_configured_caps(monkeypatch):
    monkeypatch.setattr(stream_publisher, "rtc", _FakeRtc)

    publisher = stream_publisher.StreamPublisher(
        max_framerate=20, max_bitrate=300_000
    )
    options = publisher._build_publish_options()

    assert options.kwargs["source"] == "SOURCE_CAMERA"
    # 显式关闭 simulcast：max_bitrate/max_framerate 才代表整路上限
    assert options.kwargs["simulcast"] is False
    assert options.kwargs["video_encoding"].kwargs == {
        "max_framerate": 20.0,
        "max_bitrate": 300_000,
    }


def test_publisher_clamps_max_bitrate_to_int32(monkeypatch):
    monkeypatch.setattr(stream_publisher, "rtc", _FakeRtc)

    publisher = stream_publisher.StreamPublisher(
        max_framerate=20,
        max_bitrate=3_000_000_000,
    )

    assert publisher._max_bitrate == 2_147_483_647


def test_camera_fps_is_clamped_to_max_framerate():
    manager = CameraManager(
        session=object(),
        camera_streaming_cfg={
            "default_fps": 30,
            "max_framerate": 15,
            "camera_overrides": {
                "front": {"fps": 25},
                "wrist": {"fps": 10},
            },
        },
    )

    assert manager._camera_fps("front") == 15
    assert manager._camera_fps("wrist") == 10
    assert manager._camera_fps("missing") == 15


def test_capability_fps_is_clamped_to_max_framerate():
    capabilities = CameraCapture.enumerate_cameras(
        camera_device_map={"front": "front"},
        default_fps=30,
        max_framerate=12,
        camera_overrides={"front": {"fps": 25}},
    )

    assert capabilities[0].fps == 12
