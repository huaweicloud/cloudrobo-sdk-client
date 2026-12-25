"""Tests for per-camera measured RTC bitrate reporting."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cloudrobo_r2c.camera.camera_manager import CameraManager
from cloudrobo_r2c.camera.stream_publisher import (
    CameraBitrateSample,
    StreamPublisher,
)
from cloudrobo_r2c.common.models import RtcStatsReport
from cloudrobo_r2c.common.robot_config_schema import CameraStreamingConfig


def _rtc_stats(track_identifier: str, bytes_sent: int):
    media_source = SimpleNamespace(
        WhichOneof=lambda _group: "media_source",
        media_source=SimpleNamespace(
            rtc=SimpleNamespace(id="source-1"),
            source=SimpleNamespace(track_identifier=track_identifier),
        ),
    )
    outbound = SimpleNamespace(
        WhichOneof=lambda _group: "outbound_rtp",
        outbound_rtp=SimpleNamespace(
            sent=SimpleNamespace(bytes_sent=bytes_sent),
            outbound=SimpleNamespace(
                media_source_id="source-1",
                target_bitrate=300_000.0,
                frames_per_second=19.5,
            ),
        ),
    )
    return SimpleNamespace(publisher_stats=[media_source, outbound])


class FakeStatsRoom:
    def __init__(self, stats):
        self.stats = stats

    def isconnected(self):
        return True

    async def get_rtc_stats(self):
        return self.stats


class FakeTransport:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload):
        self.published.append((topic, payload))


class FakeSession:
    project_id = "project"
    device_id = "robot-001"

    def __init__(self):
        self.transport = FakeTransport()


def test_camera_bitrate_uses_cumulative_bytes_delta():
    times = iter([10.0, 12.0])
    publisher = StreamPublisher(
        max_framerate=20,
        max_bitrate=300_000,
        clock=lambda: next(times),
    )
    publisher._publications = {
        "front": SimpleNamespace(sid="pub-front", name="camera-front")
    }
    publisher._tracks = {
        "front": SimpleNamespace(sid="track-front", name="camera-front")
    }

    samples = iter(
        [
            _rtc_stats("camera-front", 1_000),
            _rtc_stats("camera-front", 1_300),
        ]
    )

    # Room.get_rtc_stats is awaited, so expose an async callable instead.
    async def get_stats():
        return next(samples)

    publisher._room = FakeStatsRoom(None)
    publisher._room.get_rtc_stats = get_stats

    first = asyncio.run(publisher.sample_camera_bitrates())["front"]
    second = asyncio.run(publisher.sample_camera_bitrates())["front"]

    assert first.measured is False
    assert first.bitrate_bps == 0.0
    assert second.measured is True
    assert second.bitrate_bps == pytest.approx(1_200.0)
    assert second.target_bitrate_bps == pytest.approx(300_000.0)
    assert second.fps == pytest.approx(19.5)
    assert second.bytes_sent == 1_300
    assert second.track_sid == "pub-front"


def test_camera_manager_publishes_rtc_stats_topic():
    session = FakeSession()
    manager = CameraManager(session=session)
    manager._publish_rtc_stats_report(
        {
            "front": CameraBitrateSample(
                camera_id="front",
                bitrate_bps=812_345.0,
                target_bitrate_bps=900_000.0,
                fps=19.0,
                bytes_sent=9_876_543,
                track_sid="pub-front",
                measured=True,
            )
        },
        "camera-robot-001",
    )

    topic, payload = session.transport.published[0]
    report = RtcStatsReport.from_protobuf(payload)
    assert topic == "project/robot-001/device/rtc_stats"
    assert report.device_id == "robot-001"
    assert report.room == "camera-robot-001"
    assert report.videos[0].camera_id == "front"
    assert report.videos[0].bitrate_bps == pytest.approx(812_345.0)
    assert report.videos[0].measured is True


def test_max_bitrate_rejects_int32_overflow():
    assert CameraStreamingConfig(max_bitrate=2_147_483_647).max_bitrate == (
        2_147_483_647
    )
    with pytest.raises(ValidationError):
        CameraStreamingConfig(max_bitrate=2_147_483_648)
