"""CloudRobo VLN path preview and locally authorized tracking."""

from __future__ import annotations

import fcntl
import logging
import math
import os
import select
import termios
import threading
import time
import tty
from collections.abc import Mapping
from numbers import Real

from .adapter import GenisomL1Adapter
from .navigation import FOLLOW_XY_MAX_AXIS, Pose2D, WaypointFollower, waypoint_rows
from .udp_backend import STANDING

AXIS_LEASE_S = 0.15
FOLLOW_XY_WINDOW_S = 10.0
ACTION_FUTURE_TOLERANCE_MS = 500
ACTION_MAX_AGE_MS = 3000
NS_PER_MS = 1_000_000

logger = logging.getLogger(__name__)

_Q25_WAYPOINT_NAMES = tuple(
    f"{axis}{i}" for i in range(8) for axis in ("x", "y", "yaw_sin", "yaw_cos")
)


def _named_values(names, values):
    names = [] if names is None else list(names)
    values = [] if values is None else list(values)
    if len(values) == 1 and isinstance(values[0], (list, tuple)):
        values = list(values[0])
    if (
        len(names) != len(values)
        or not all(isinstance(n, str) for n in names)
        or len(set(names)) != len(names)
    ):
        return {}
    return dict(zip(names, values))


def normalize_vln_reply(command):
    """Support the official Q25 sample's named joints as well as the v2 extension."""
    out = dict(command)
    reply = _named_values(out.get("flash_reply_names"), out.get("flash_reply_positions"))
    if set(("call_method", "reset_status")) <= reply.keys():
        out["flash_reset_ack"] = bool(reply["call_method"] == 0 and reply["reset_status"] == 0)
        if reply["call_method"] == 1:
            out["flash_infer_ok"] = bool(reply["reset_status"] == 0)
    named = _named_values(out.get("flash_joint_names"), out.get("flash_joint_positions"))
    if set(named) == set(_Q25_WAYPOINT_NAMES):
        path = [named[k] for k in _Q25_WAYPOINT_NAMES]
        if not all(
            isinstance(n, Real) and not isinstance(n, bool) and math.isfinite(n) for n in path
        ):
            raise ValueError("Non-finite named VLN waypoints")
        ext = out.get("vln_action")
        if ext is not None:
            existing = [n for row in waypoint_rows(ext) for n in row]
            if not all(
                math.isclose(x, y, rel_tol=1e-6, abs_tol=1e-6) for x, y in zip(path, existing)
            ):
                raise ValueError("Conflicting named and extension VLN waypoints")
        out["vln_action"] = path
    return out


def validate_vln_action_timestamp(stamp, received_at_ms: int) -> int:
    """Resolve a fresh SDK millisecond or CloudRobo nanosecond Unix timestamp."""
    if type(stamp) is int and 0 < stamp <= (1 << 63) - 1:
        # The SDK forwards the timestamp unchanged. Test both wire encodings
        # against the same receive clock and existing freshness window.
        for unit_scale in (1, NS_PER_MS):
            age = received_at_ms * unit_scale - stamp
            if -ACTION_FUTURE_TOLERANCE_MS * unit_scale <= age < ACTION_MAX_AGE_MS * unit_scale:
                return stamp // unit_scale
    raise ValueError("Expired VLN action timestamp")


def _planar(sample) -> Pose2D:
    x, y, _, qx, qy, qz, qw = sample.pose
    yaw = math.atan2(2 * (qw * qz + qx * qy), 1 - 2 * (qy * qy + qz * qz))
    return Pose2D(x, y, yaw)


class GenisomVLNAdapter(GenisomL1Adapter):
    """The only cloud commands accepted are waypoint proposals and stop."""

    def __init__(self, config: Mapping) -> None:
        super().__init__({**config, "allow_special": False, "allow_full_input": False})
        if self.sensors is None:
            raise ValueError("VLN requires navigation_sensors")
        self.encoding = config.get("yaw_encoding")
        self.follow_xy = config.get("follow_xy") is True
        if self.allow_motion or self.encoding is not None:
            self._new_follower()
        self._terminal = None
        self._attributes = None
        self._shutdown = threading.Event()
        self._thread = None
        self._candidate = None
        self._pinned = False
        self._owns_control = False
        self._arm_at = 0.0
        self._last_control_tick = None
        self._last_seen_id = -1
        self._last_approved_frame = -math.inf
        self._last_reported_index = None
        self._follow_deadline = None

    def _report(self, text: str) -> None:
        logger.info("VLN %s", text)

    def _new_follower(self) -> WaypointFollower:
        if self.follow_xy:
            return WaypointFollower(
                yaw_encoding=self.encoding, follow_xy=True, max_axis=FOLLOW_XY_MAX_AXIS
            )
        return WaypointFollower(yaw_encoding=self.encoding)

    def _open_terminal(self) -> None:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NONBLOCK | os.O_NOCTTY, 0o600)
        try:
            if os.tcgetpgrp(fd) != os.getpgrp():
                raise RuntimeError("VLN execution requires the foreground local terminal")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._attributes = termios.tcgetattr(fd)
            tty.setcbreak(fd)
        except BaseException:
            os.close(fd)
            raise
        self._terminal = fd

    def _close_terminal(self) -> None:
        if self._terminal is not None:
            try:
                termios.tcsetattr(self._terminal, termios.TCSANOW, self._attributes)
            finally:
                os.close(self._terminal)
                self._terminal = None

    def connect(self) -> None:
        with self.lock:
            if self.started:
                return
            if self.allow_motion:
                self._open_terminal()
            try:
                super().connect()
                self._last_seen_id = -1
                self._last_approved_frame = -math.inf
                self._shutdown.clear()
                if self.allow_motion:
                    self._thread = threading.Thread(
                        target=self._monitor, name="L1-VLN", daemon=True
                    )
                    self._thread.start()
                    approval = (
                        f"跟随最新 XY 最多 {FOLLOW_XY_WINDOW_S:g} 秒"
                        if self.follow_xy
                        else "单次执行"
                    )
                    self._report(
                        f"g 锁定当前轨迹，Enter {approval}；c / 空格 / Esc 停止，Ctrl+C 退出"
                    )
                else:
                    self._report("PREVIEW 仅显示云轨迹")
            except BaseException:
                try:
                    super().disconnect()
                finally:
                    self._close_terminal()
                raise

    def disconnect(self) -> None:
        self._shutdown.set()
        with self.lock:
            try:
                self._halt("disconnect")
            finally:
                try:
                    super().disconnect()
                finally:
                    self._close_terminal()
        if self._thread is not None:
            self._thread.join()
            self._thread = None

    def _halt(self, reason: str) -> None:
        owned, self._owns_control = self._owns_control, False
        candidate = self._candidate
        self._candidate = None
        self._pinned = False
        self.armed = False
        self._follow_deadline = None
        self._last_control_tick = None
        self._last_reported_index = None
        if owned:
            self.backend.request("stop")
        if owned or candidate is not None:
            self._report(f"STOP {reason} id={candidate[0] if candidate is not None else 'none'}")

    def _path_stop_reason(self, now: float) -> str | None:
        if self._follow_deadline is not None and now >= self._follow_deadline:
            return "follow_window_elapsed"
        if (
            self._candidate is not None
            and now - self._candidate[1] >= self._candidate[2].path_timeout_s
        ):
            return "expired"
        return None

    def send_action(self, command: Mapping) -> None:
        with self.lock:
            if not self.started or self._shutdown.is_set():
                raise RuntimeError("VLN adapter is disconnected")
            try:
                command = normalize_vln_reply(command)
                if command.get("primitive") == "stop":
                    self._halt("cloud_stop")
                    return
                if any(
                    key in command and command[key] is not None
                    for key in ("primitive", "twist", "remote", "deadline_monotonic_ns")
                ):
                    raise ValueError("VLN accepts path proposals and stop only")
                if command.get("flash_reset_ack") is True:
                    ref = self.sensors.reference(command.get("id"))
                    if ref is not None and 0 <= time.monotonic() - ref.monotonic_s < 3.0:
                        self.sensors.flash_method = 1
                    self._halt("model_reset_ack")
                    self._report(f"RESET_ACK id={command.get('id')}")
                    return
                if self.follow_xy and command.get("flash_infer_ok") is False:
                    self._halt("flash_inference_unsuccessful")
                    self._report(
                        f"NO_PATH id={command.get('id')} reason=flash_inference_unsuccessful"
                    )
                    return
                if command.get("vln_action") is None:
                    return
                self._receive_path(command)
            except (ValueError, TypeError, OverflowError):
                self._halt("rejected")
                raise

    def _receive_path(self, command: Mapping) -> None:
        obs_id, stamp = command.get("id"), command.get("timestamp")
        if type(obs_id) is not int or obs_id <= self._last_seen_id:
            raise ValueError("Missing, duplicate or out-of-order VLN observation id")
        validate_vln_action_timestamp(stamp, time.time_ns() // NS_PER_MS)
        ref = self.sensors.reference(obs_id)
        now = time.monotonic()
        if ref is None or not 0 <= now - ref.monotonic_s < 3.0:
            raise ValueError("Cloud reply has no current aligned observation")
        self._last_seen_id = obs_id
        rows = waypoint_rows(command["vln_action"])
        if not all(
            isinstance(v, Real) and not isinstance(v, bool) and math.isfinite(v)
            for row in rows
            for v in row
        ):
            raise ValueError("Invalid VLN waypoint numbers")
        rows = tuple(tuple(float(value) for value in row) for row in rows)
        if all(v == 0 for row in rows for v in row):
            self._halt("reset")
            self._report(f"NO_PATH id={obs_id} reason=zero_path")
            return
        # Origins and angles are interpreted only for a confirmed model encoding.
        # An unknown encoding may still be inspected as raw numbers in preview.
        if self.encoding is not None:
            follower = self._new_follower()
            follower.submit(rows, _planar(ref), observed_at=ref.monotonic_s, now=now)
        if self.follow_xy and self._owns_control:
            stop_reason = self._path_stop_reason(now)
            if stop_reason is not None:
                # A fresh path can become pending, but it cannot restore an expired approval.
                self._halt(stop_reason)
            elif ref.monotonic_s > self._candidate[1]:
                previous_id = self._candidate[0]
                self._candidate = (obs_id, ref.monotonic_s, follower)
                self._last_approved_frame = ref.monotonic_s
                self._last_reported_index = None
                self._report(f"UPDATE id={obs_id} replaces={previous_id} xy_only=true")
                return
        if self._pinned or self._owns_control:
            return
        if self.allow_motion:
            self._candidate = (obs_id, ref.monotonic_s, follower)
        self._report(
            f"PATH id={obs_id} yaw={self.encoding or 'unconfirmed/raw'} "
            f"follow_xy={self.follow_xy} age_ms={(now - ref.monotonic_s) * 1000:.0f} base_link={rows}"
        )

    def _handle_key(self, key: int) -> None:
        if key in (ord("c"), 32, 27):
            self._halt("operator_cancel")
        elif key == ord("g") and self._candidate and not self._pinned and not self._owns_control:
            self._pinned = True
            self._report(f"SELECT id={self._candidate[0]} 按 Enter 确认")
        elif key == ord("g") and self._candidate is None:
            self._report("SELECT_WAIT no_candidate")
        elif key in (10, 13) and self._pinned and not self._owns_control:
            image_at = self._candidate[1]
            if (
                image_at <= self._last_approved_frame
                or time.monotonic() - image_at >= self._candidate[2].path_timeout_s
            ):
                self._halt("expired")
                return
            state = self.backend.request("status")
            pose = self.sensors.current_pose(state)
            velocity = state.get("body_velocity", ())
            if (
                not self._ready(state, pose)
                or len(velocity) < 3
                or not all(math.isfinite(v) and abs(v) <= 0.10 for v in velocity[:3])
            ):
                self._halt("not_stationary_or_missing_feedback")
                return
            self._owns_control = True
            self._last_approved_frame = image_at
            self._arm_at = time.monotonic()
            if self.follow_xy:
                self._follow_deadline = self._arm_at + FOLLOW_XY_WINDOW_S
            self._last_control_tick = self._arm_at
            self.backend.request("arm")
            self._report(f"REQUEST_CONTROL id={self._candidate[0]}")
        elif key in (10, 13) and not self._pinned:
            self._report("CONFIRM_WAIT no_selected_path")

    def _ready(self, state, pose) -> bool:
        return (
            state.get("connected") is True
            and state.get("control_mode") in STANDING
            and pose is not None
            and self.sensors.frame() is not None
        )

    def _tick(self) -> None:
        if self._candidate is None:
            return
        obs_id, observed_at, follower = self._candidate
        now = time.monotonic()
        if stop_reason := self._path_stop_reason(now):
            self._halt(stop_reason)
            return
        if not self._owns_control:
            return
        if now - self._last_control_tick >= AXIS_LEASE_S:
            self._halt("control_loop_interrupted")
            return
        self._last_control_tick = now
        state = self.backend.request("status")
        pose = self.sensors.current_pose(state)
        if not self._ready(state, pose):
            self._halt("lost_image_pose_or_standing")
            return
        if state.get("is_sdk_mode") is not True or (
            self.kind == "native" and not state.get("arm_requested")
        ):
            if self.armed or time.monotonic() - self._arm_at >= 0.5:
                self._halt("lost_control")
            return
        if not self.armed:
            self.armed = True
            self._report(f"CONTROL_CONFIRMED id={obs_id}")
        now = time.monotonic()
        if now - self._last_control_tick >= AXIS_LEASE_S:
            self._halt("control_loop_interrupted")
            return
        axes = follower.step(_planar(pose), pose_at=pose.monotonic_s, now=now, armed=True)
        if axes.status != "tracking":
            self._halt(axes.status)
            return
        cutoff = min(
            now + AXIS_LEASE_S,
            observed_at + follower.path_timeout_s,
            pose.monotonic_s + follower.max_pose_age_s,
        )
        if self._follow_deadline is not None:
            cutoff = min(cutoff, self._follow_deadline)
        self.backend.request(
            "drive",
            forward=axes.forward,
            lateral=axes.lateral,
            yaw=axes.yaw,
            duration_s=AXIS_LEASE_S,
            deadline_monotonic_ns=int(cutoff * 1e9),
        )
        if self._last_reported_index != axes.waypoint_index:
            self._report(
                f"TRACK id={obs_id} point={axes.waypoint_index + 1}/8 "
                f"axes=({axes.forward:.2f},{axes.lateral:.2f},{axes.yaw:.2f})"
            )
            self._last_reported_index = axes.waypoint_index

    def _monitor(self) -> None:
        while not self._shutdown.wait(0.05):
            with self.lock:
                if self._shutdown.is_set():
                    return
                try:
                    if os.tcgetpgrp(self._terminal) != os.getpgrp():
                        raise RuntimeError("terminal is no longer foreground")
                    if select.select([self._terminal], [], [], 0)[0]:
                        keys = os.read(self._terminal, 64)
                        if not keys:
                            raise OSError("operator terminal closed")
                        for key in keys:
                            self._handle_key(key)
                    self._tick()
                except Exception as exc:
                    # A lost operator terminal or backend failure ends execution
                    # for this session; the independent UDP lease also expires.
                    self._shutdown.set()
                    try:
                        self._halt("monitor_error")
                    finally:
                        self._report(f"DISABLED {type(exc).__name__}: {exc}")
                    return


def create_adapter(config: Mapping, **_) -> GenisomVLNAdapter:
    return GenisomVLNAdapter(config)
