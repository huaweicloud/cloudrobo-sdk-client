"""Follow eight image-relative VLN waypoints using local odometry.

This module performs no I/O. Its caller owns the actuator lease and calls
step with fresh odometry for each renewal. All times below are local monotonic
seconds; all planar poses share one continuous odometry frame.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from numbers import Real

WAYPOINT_ORIENTATION_TOLERANCE = 0.05
HALF_ANGLE_MIN_HEADING_NORM = 1e-6
FOLLOW_XY_MAX_AXIS = 0.10


def waypoint_heading_norm_ok(norm: float, yaw_encoding: str) -> bool:
    if yaw_encoding == "half_angle":
        # Flash predicts a heading vector. Scaling it leaves atan2 unchanged.
        return math.isfinite(norm) and norm >= HALF_ANGLE_MIN_HEADING_NORM
    return abs(norm - 1.0) <= WAYPOINT_ORIENTATION_TOLERANCE


@dataclass(frozen=True)
class Pose2D:
    x: float
    y: float
    yaw: float


@dataclass(frozen=True)
class NavCommand:
    """Normalized L1 semantic axes, with left translation and left turn positive."""

    status: str
    waypoint_index: int | None = None
    forward: float = 0.0
    lateral: float = 0.0
    yaw: float = 0.0


def _finite(value: object) -> bool:
    return isinstance(value, Real) and not isinstance(value, bool) and math.isfinite(value)


def _valid_pose(pose: Pose2D | None) -> bool:
    return isinstance(pose, Pose2D) and all(_finite(v) for v in (pose.x, pose.y, pose.yaw))


def _angle(radians: float) -> float:
    return math.atan2(math.sin(radians), math.cos(radians))


def _sequence(values) -> tuple:
    if isinstance(values, (str, bytes, bytearray, Mapping)):
        raise ValueError("Expected numeric waypoint data")
    try:
        return tuple(values)
    except TypeError as exc:
        raise ValueError("Expected a sequence of waypoints") from exc


def waypoint_rows(values) -> tuple:
    data = _sequence(values)
    if len(data) == 1:
        data = _sequence(data[0])
    if len(data) == 32:
        return tuple(data[i : i + 4] for i in range(0, 32, 4))
    if len(data) == 8:
        rows = tuple(_sequence(row) for row in data)
        if all(len(row) == 4 for row in rows):
            return rows
    raise ValueError("Expected eight waypoints of four numbers each")


class WaypointFollower:
    """Caller serializes submit, step and cancel; the newest valid path replaces the old one."""

    def __init__(
        self,
        *,
        yaw_encoding: str,
        max_axis: float = 0.20,
        position_tolerance_m: float = 0.08,
        yaw_tolerance_rad: float = 0.12,
        max_pose_age_s: float = 0.5,
        path_timeout_s: float = 3.0,
        max_waypoint_m: float = 3.0,
        follow_xy: bool = False,
    ) -> None:
        if yaw_encoding not in ("full_angle", "half_angle"):
            raise ValueError("Confirm the model yaw encoding: full_angle or half_angle")
        limits = (
            max_axis,
            position_tolerance_m,
            yaw_tolerance_rad,
            max_pose_age_s,
            path_timeout_s,
            max_waypoint_m,
        )
        if not all(_finite(v) and v > 0 for v in limits) or max_axis > 0.20:
            raise ValueError("Limits must be finite and positive; max_axis must be <= 0.20")
        self.yaw_encoding = yaw_encoding
        self.follow_xy = follow_xy
        self.max_axis = min(max_axis, FOLLOW_XY_MAX_AXIS) if follow_xy else max_axis
        self.position_tolerance_m = position_tolerance_m
        self.yaw_tolerance_rad = yaw_tolerance_rad
        self.max_pose_age_s = max_pose_age_s
        self.path_timeout_s = path_timeout_s
        self.max_waypoint_m = max_waypoint_m
        self._targets: tuple[Pose2D, ...] = ()
        self._index = 0
        self._observed_at = -math.inf
        self.status = "idle"

    def submit(self, values, observation_pose: Pose2D, *, observed_at: float, now: float) -> None:
        """Anchor every point to the image pose. A rejected path clears pending motion."""
        self._targets = ()
        self.status = "rejected"
        if not _valid_pose(observation_pose):
            raise ValueError("An odometry pose at image capture is required")
        if (
            not _finite(now)
            or not _finite(observed_at)
            or not 0 <= now - observed_at < self.path_timeout_s
        ):
            raise ValueError("Invalid or expired image timestamp")
        if observed_at <= self._observed_at:
            raise ValueError("Replayed or out-of-order image timestamp")

        c, s = math.cos(observation_pose.yaw), math.sin(observation_pose.yaw)
        targets = []
        for row in waypoint_rows(values):
            if not all(_finite(v) for v in row):
                raise ValueError("Waypoint values must be finite numbers")
            x, y, yaw_sin, yaw_cos = map(float, row)
            if math.hypot(x, y) > self.max_waypoint_m:
                raise ValueError("Waypoint exceeds the configured radius from the observation")
            yaw = 0.0
            if not self.follow_xy:
                if not waypoint_heading_norm_ok(math.hypot(yaw_sin, yaw_cos), self.yaw_encoding):
                    if self.yaw_encoding == "half_angle":
                        raise ValueError("Waypoint half-angle heading is near zero or non-finite")
                    raise ValueError("Waypoint orientation must be a unit sine/cosine pair")
                yaw = math.atan2(yaw_sin, yaw_cos)
                if self.yaw_encoding == "half_angle":
                    yaw *= 2
            targets.append(
                Pose2D(
                    observation_pose.x + c * x - s * y,
                    observation_pose.y + s * x + c * y,
                    _angle(observation_pose.yaw + yaw),
                )
            )
        self._targets = tuple(targets)
        self._observed_at = observed_at
        self._index = 0
        self.status = "tracking"

    def _stop(self, status: str) -> NavCommand:
        self._targets = ()
        self.status = status
        return NavCommand(status)

    def cancel(self) -> NavCommand:
        return self._stop("cancelled")

    def step(self, pose: Pose2D | None, *, pose_at: float, now: float, armed: bool) -> NavCommand:
        if armed is not True:
            return self._stop("disarmed")
        if not self._targets:
            return NavCommand(self.status)
        if not _finite(now) or not 0 <= now - self._observed_at < self.path_timeout_s:
            return self._stop("expired")
        if (
            not _valid_pose(pose)
            or not _finite(pose_at)
            or not 0 <= now - pose_at <= self.max_pose_age_s
        ):
            return self._stop("stale_pose")

        while self._index < len(self._targets):
            target = self._targets[self._index]
            dx, dy = target.x - pose.x, target.y - pose.y
            distance = math.hypot(dx, dy)
            yaw_error = 0.0 if self.follow_xy else _angle(target.yaw - pose.yaw)
            if distance <= self.position_tolerance_m and abs(yaw_error) <= self.yaw_tolerance_rad:
                self._index += 1
                continue

            # Unit proportional gains: normalized axis per metre or radian.
            # Limit the planar vector as a whole to preserve its direction.
            c, s = math.cos(pose.yaw), math.sin(pose.yaw)
            forward = c * dx + s * dy
            # The follow trial only has a front camera. A path pointing behind
            # the current body is a stop condition, not permission to reverse.
            if self.follow_xy and forward < -1e-6:
                return self._stop("target_behind")
            scale = (
                min(1.0, self.max_axis / distance) if distance > self.position_tolerance_m else 0.0
            )
            yaw = (
                min(self.max_axis, max(-self.max_axis, yaw_error))
                if abs(yaw_error) > self.yaw_tolerance_rad
                else 0.0
            )
            return NavCommand(
                "tracking", self._index, forward * scale, (-s * dx + c * dy) * scale, yaw
            )
        return self._stop("complete")
