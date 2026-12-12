"""NavigationState wrapper for the LingLoong adapter package.

The proto lives in this package (``proto/navigation_state.proto``) and is
compiled to ``models/generated/navigation_state_pb2.py`` at build time; it is
intentionally not part of r2c core protos.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List

from cloudrobo_r2c.common.models.wrappers.validators import (
    ValidationError,
    normalize_proto_timestamp,
    validate_type,
)
from google.protobuf.timestamp_pb2 import Timestamp

try:
    from .models.generated import navigation_state_pb2
except Exception:  # pragma: no cover - generated only at build time
    try:
        from models.generated import navigation_state_pb2  # type: ignore
    except Exception:
        navigation_state_pb2: Any = None  # type: ignore[no-redef]


def _pose_data(value: Any, field_name: str) -> List[float]:
    if isinstance(value, dict):
        value = value.get("data")
    if value is None:
        return []
    if isinstance(value, (str, bytes)):
        raise ValidationError(
            f"NavigationState: Field {field_name!r} must be a numeric sequence"
        )
    try:
        return [float(v) for v in value]
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            f"NavigationState: Field {field_name!r} must be numeric: {exc}"
        ) from exc


def _string(value: Any, field_name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError(
            f"NavigationState: Field {field_name!r} must be a string, "
            f"got {type(value).__name__}"
        )
    return value


@dataclass
class NavigationState:
    timestamp: Timestamp
    source: str = ""
    goal_id: str = ""
    task_id: str = ""
    state: str = ""
    target: str = ""
    route: List[str] = field(default_factory=list)
    task_status: int = 0
    current_station: str = ""
    arrived: bool = False
    position_error_m: float = 0.0
    yaw_error_rad: float = 0.0
    error: str = ""
    current_pose: List[float] = field(default_factory=list)
    target_pose: List[float] = field(default_factory=list)
    confidence: float = 0.0
    map_name: str = ""
    map_md5: str = ""
    available_stations: List[str] = field(default_factory=list)
    is_stop: bool = False
    vx: float = 0.0
    vy: float = 0.0
    w: float = 0.0

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "NavigationState":
        validate_type(data, dict, "data", "NavigationState")

        timestamp = normalize_proto_timestamp(
            data.get("timestamp"), "timestamp", "NavigationState"
        )
        route = data.get("route") or []
        if not isinstance(route, (list, tuple)):
            raise ValidationError(
                "NavigationState: Field 'route' must be a list of strings"
            )
        available = data.get("available_stations") or []
        if not isinstance(available, (list, tuple)):
            raise ValidationError(
                "NavigationState: Field 'available_stations' must be a list of strings"
            )
        task_status = data.get("task_status", 0)
        if isinstance(task_status, bool) or not isinstance(task_status, int):
            raise ValidationError(
                "NavigationState: Field 'task_status' must be an int"
            )
        arrived = data.get("arrived", False)
        if not isinstance(arrived, bool):
            raise ValidationError(
                "NavigationState: Field 'arrived' must be a bool"
            )
        is_stop = data.get("is_stop", False)
        if not isinstance(is_stop, bool):
            raise ValidationError(
                "NavigationState: Field 'is_stop' must be a bool"
            )

        return cls(
            timestamp=timestamp,
            source=_string(data.get("source"), "source"),
            goal_id=_string(data.get("goal_id"), "goal_id"),
            task_id=_string(data.get("task_id"), "task_id"),
            state=_string(data.get("state"), "state"),
            target=_string(data.get("target"), "target"),
            route=[_string(v, "route[]") for v in route],
            task_status=task_status,
            current_station=_string(data.get("current_station"), "current_station"),
            arrived=arrived,
            position_error_m=float(data.get("position_error_m", 0.0) or 0.0),
            yaw_error_rad=float(data.get("yaw_error_rad", 0.0) or 0.0),
            error=_string(data.get("error"), "error"),
            current_pose=_pose_data(data.get("current_pose"), "current_pose"),
            target_pose=_pose_data(data.get("target_pose"), "target_pose"),
            confidence=float(data.get("confidence", 0.0) or 0.0),
            map_name=_string(data.get("map_name"), "map_name"),
            map_md5=_string(data.get("map_md5"), "map_md5"),
            available_stations=[_string(v, "available_stations[]") for v in available],
            is_stop=is_stop,
            vx=float(data.get("vx", 0.0) or 0.0),
            vy=float(data.get("vy", 0.0) or 0.0),
            w=float(data.get("w", 0.0) or 0.0),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "timestamp": self.timestamp.ToMilliseconds(),
            "source": self.source,
            "goal_id": self.goal_id,
            "task_id": self.task_id,
            "state": self.state,
            "target": self.target,
            "route": list(self.route),
            "task_status": self.task_status,
            "current_station": self.current_station,
            "arrived": self.arrived,
            "position_error_m": self.position_error_m,
            "yaw_error_rad": self.yaw_error_rad,
            "error": self.error,
            "current_pose": {"data": list(self.current_pose)},
            "target_pose": {"data": list(self.target_pose)},
            "confidence": self.confidence,
            "map_name": self.map_name,
            "map_md5": self.map_md5,
            "available_stations": list(self.available_stations),
            "is_stop": self.is_stop,
            "vx": self.vx,
            "vy": self.vy,
            "w": self.w,
        }

    def to_protobuf(self) -> Any:
        if navigation_state_pb2 is None:
            raise ImportError("NavigationState protobuf code not generated")

        pb = navigation_state_pb2.NavigationState()
        pb.timestamp.CopyFrom(self.timestamp)
        pb.source = self.source
        pb.goal_id = self.goal_id
        pb.task_id = self.task_id
        pb.state = self.state
        pb.target = self.target
        pb.route.extend(self.route)
        pb.task_status = self.task_status
        pb.current_station = self.current_station
        pb.arrived = self.arrived
        pb.position_error_m = self.position_error_m
        pb.yaw_error_rad = self.yaw_error_rad
        pb.error = self.error
        pb.current_pose.data.extend(self.current_pose)
        pb.target_pose.data.extend(self.target_pose)
        pb.confidence = self.confidence
        pb.map_name = self.map_name
        pb.map_md5 = self.map_md5
        pb.available_stations.extend(self.available_stations)
        pb.is_stop = self.is_stop
        pb.vx = self.vx
        pb.vy = self.vy
        pb.w = self.w
        return pb

    def serialize(self) -> bytes:
        return self.to_protobuf().SerializeToString()

    @classmethod
    def from_protobuf(cls, payload: bytes) -> "NavigationState":
        if navigation_state_pb2 is None:
            raise ImportError("NavigationState protobuf code not generated")

        pb = navigation_state_pb2.NavigationState()
        pb.ParseFromString(payload)
        return cls(
            timestamp=_copy_timestamp(pb.timestamp),
            source=pb.source,
            goal_id=pb.goal_id,
            task_id=pb.task_id,
            state=pb.state,
            target=pb.target,
            route=list(pb.route),
            task_status=pb.task_status,
            current_station=pb.current_station,
            arrived=pb.arrived,
            position_error_m=pb.position_error_m,
            yaw_error_rad=pb.yaw_error_rad,
            error=pb.error,
            current_pose=list(pb.current_pose.data),
            target_pose=list(pb.target_pose.data),
            confidence=pb.confidence,
            map_name=pb.map_name,
            map_md5=pb.map_md5,
            available_stations=list(pb.available_stations),
            is_stop=pb.is_stop,
            vx=pb.vx,
            vy=pb.vy,
            w=pb.w,
        )


def _copy_timestamp(value: Timestamp) -> Timestamp:
    ts = Timestamp()
    ts.CopyFrom(value)
    return ts


__all__ = ["NavigationState", "Pose7D", "navigation_state_pb2"]


@dataclass
class Pose7D:
    """Local mirror of the proto Pose7D payload (list of doubles)."""

    data: List[float] = field(default_factory=list)

    def __iter__(self):
        return iter(self.data)

    def __getitem__(self, index: int) -> float:
        return self.data[index]

    def __len__(self) -> int:
        return len(self.data)
