"""RTC bitrate statistics reporting model (uplink: device/rtc_stats)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List

from .validators import validate_type

logger = logging.getLogger(__name__)

try:
    from ..generated import rtc_stats_pb2
except Exception:
    rtc_stats_pb2 = None


@dataclass
class VideoRtcStats:
    """Measured outbound statistics for one camera video track."""

    camera_id: str = ""
    bitrate_bps: float = 0.0
    target_bitrate_bps: float = 0.0
    fps: float = 0.0
    bytes_sent: int = 0
    track_sid: str = ""
    measured: bool = False

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "VideoRtcStats":
        validate_type(data, dict, "data", "VideoRtcStats")
        return cls(
            camera_id=str(data.get("camera_id", "")),
            bitrate_bps=float(data.get("bitrate_bps", 0.0)),
            target_bitrate_bps=float(data.get("target_bitrate_bps", 0.0)),
            fps=float(data.get("fps", 0.0)),
            bytes_sent=int(data.get("bytes_sent", 0)),
            track_sid=str(data.get("track_sid", "")),
            measured=bool(data.get("measured", False)),
        )

    @classmethod
    def from_protobuf(cls, pb: Any) -> "VideoRtcStats":
        return cls(
            camera_id=pb.camera_id,
            bitrate_bps=float(pb.bitrate_bps),
            target_bitrate_bps=float(pb.target_bitrate_bps),
            fps=float(pb.fps),
            bytes_sent=int(pb.bytes_sent),
            track_sid=pb.track_sid,
            measured=bool(pb.measured),
        )

    def to_protobuf(self, pb: Any) -> Any:
        pb.camera_id = self.camera_id
        pb.bitrate_bps = float(self.bitrate_bps)
        pb.target_bitrate_bps = float(self.target_bitrate_bps)
        pb.fps = float(self.fps)
        pb.bytes_sent = int(self.bytes_sent)
        pb.track_sid = self.track_sid
        pb.measured = bool(self.measured)
        return pb

    def to_dict(self) -> Dict[str, Any]:
        return {
            "camera_id": self.camera_id,
            "bitrate_bps": self.bitrate_bps,
            "target_bitrate_bps": self.target_bitrate_bps,
            "fps": self.fps,
            "bytes_sent": self.bytes_sent,
            "track_sid": self.track_sid,
            "measured": self.measured,
        }


@dataclass
class RtcStatsReport:
    """Periodic per-camera RTC statistics payload."""

    device_id: str = ""
    room: str = ""
    videos: List[VideoRtcStats] = field(default_factory=list)
    timestamp: int = 0

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RtcStatsReport":
        validate_type(data, dict, "data", "RtcStatsReport")
        raw_videos = data.get("videos", [])
        if not isinstance(raw_videos, list):
            raise TypeError(
                "RtcStatsReport: Field 'videos' must be a list, "
                f"got {type(raw_videos).__name__}"
            )
        return cls(
            device_id=str(data.get("device_id", "")),
            room=str(data.get("room", "")),
            videos=[VideoRtcStats.from_dict(item) for item in raw_videos],
            timestamp=int(data.get("timestamp", 0)),
        )

    @classmethod
    def from_protobuf(cls, payload: bytes) -> "RtcStatsReport":
        if not rtc_stats_pb2:
            raise ImportError("Protobuf code not generated")
        pb = rtc_stats_pb2.RtcStatsReport()
        pb.ParseFromString(payload)
        return cls(
            device_id=pb.device_id,
            room=pb.room,
            videos=[VideoRtcStats.from_protobuf(item) for item in pb.videos],
            timestamp=pb.timestamp,
        )

    def to_protobuf(self) -> Any:
        if not rtc_stats_pb2:
            raise ImportError("Protobuf code not generated")
        pb = rtc_stats_pb2.RtcStatsReport()
        pb.device_id = self.device_id
        pb.room = self.room
        pb.timestamp = int(self.timestamp)
        for video in self.videos:
            video.to_protobuf(pb.videos.add())
        return pb

    def serialize(self) -> bytes:
        return self.to_protobuf().SerializeToString()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "device_id": self.device_id,
            "room": self.room,
            "videos": [video.to_dict() for video in self.videos],
            "timestamp": self.timestamp,
        }
