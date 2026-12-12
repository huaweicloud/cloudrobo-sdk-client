"""SEER native station-navigation client for the LingLoong R2C adapter.

Implements the device-side half of the R2C navigation contract:

- 3051 single-station task, 3066 fixed multi-point task, 1100 status polling.
- Explicit cloud ``nav_goal_id`` (never the action timestamp).
- Preflight: 1060 owner lock, map identity, alarms, confidence, idle/stopped.
- Task association by native ``task_id`` / ``target_id``.
- Teleop start cancels navigation and waits for a confirmed stop.

This module only speaks the SEER TCP task/status protocol; it does not touch
the LingLoong arm SDK.  Navigation state is exposed as a dict for the
package-local ``NavigationState`` protobuf (see ``navigation_state.py``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import queue
import socket
import struct
import threading
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

HEADER = struct.Struct(">BBHIH6s")
STATUS_CODES = frozenset({1000, 1004, 1020, 1060, 1100, 1301})
TASK_CODES = frozenset({3001, 3002, 3003, 3051, 3066})
MAX_BODY = 2_000_000
DEFAULT_STOPPED_SPEED = 0.02


class SeerError(RuntimeError):
    """Raised when SEER rejects or malforms a request/response."""


def _recv_exact(sock: socket.socket, length: int) -> bytes:
    data = bytearray()
    while len(data) < length:
        part = sock.recv(length - len(data))
        if not part:
            raise SeerError("Truncated SEER response")
        data.extend(part)
    return bytes(data)


def _angle_error(a: float, b: float) -> float:
    return abs(math.atan2(math.sin(a - b), math.cos(a - b)))


def _pose7(x: float, y: float, yaw: float) -> List[float]:
    """Pose7D [x, y, z, qx, qy, qz, qw] for a planar SEER pose."""
    return [float(x), float(y), 0.0, 0.0, 0.0, math.sin(yaw / 2.0), math.cos(yaw / 2.0)]


def _task_id(goal_id: str, station: str, nonce: int) -> str:
    raw = f"{goal_id}:{station}:{nonce}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


class SeerTcpApi:
    """Minimal SEER TCP API client (status port 19204 / task port 19206)."""

    def __init__(self, host: str, *, execute: bool = False, timeout_s: float = 1.0):
        self.host = str(host)
        self.execute = bool(execute)
        self.timeout_s = max(0.05, float(timeout_s))
        self._seq = 0
        self._seq_lock = threading.Lock()

    def _next_seq(self) -> int:
        with self._seq_lock:
            self._seq = (self._seq + 1) % 65536
            return self._seq

    def request(self, code: int, payload: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        if code in STATUS_CODES:
            port = 19204
        elif code in TASK_CODES:
            if not self.execute:
                raise PermissionError("SEER task API disabled (nav.execute=false)")
            port = 19206
        else:
            raise ValueError(f"SEER API not allowed: {code}")

        body = json.dumps(payload or {}, separators=(",", ":"), allow_nan=False).encode()
        if len(body) > 8192:
            raise SeerError("Oversized SEER request")
        seq = self._next_seq()
        header = HEADER.pack(0x5A, 1, seq, len(body), code, bytes(6))

        with socket.create_connection((self.host, port), timeout=self.timeout_s) as sock:
            sock.settimeout(self.timeout_s)
            sock.sendall(header + body)
            raw_header = _recv_exact(sock, HEADER.size)
            magic, version, echoed, length, reply_code, reserved = HEADER.unpack(raw_header)
            if (magic, version, echoed, reply_code) != (0x5A, 1, seq, code + 10000):
                raise SeerError("SEER response identity mismatch")
            if length > MAX_BODY:
                raise SeerError("SEER response too large")
            if reserved not in (bytes(6), struct.pack(">H", code) + bytes(4)):
                raise SeerError("Invalid SEER response framing")
            raw = _recv_exact(sock, length)

        try:
            result = json.loads(raw)
        except ValueError as exc:
            raise SeerError(f"Invalid SEER JSON: {exc}") from exc
        if not isinstance(result, dict):
            raise SeerError("SEER response is not an object")
        if code != 4011 and result.get("ret_code") != 0:
            raise SeerError(f"SEER rejected API {code}: {result.get('ret_code')}")
        return result


class SeerNavClient:
    """Threaded SEER navigation task client.

    Public methods are non-blocking except ``cancel_and_wait_stopped``, which
    is used when a teleop session starts and must wait for a confirmed stop.
    """

    def __init__(self, config: Mapping[str, Any]):
        cfg = dict(config or {})
        self.host = str(cfg.get("host", "192.168.1.204"))
        self.execute = bool(cfg.get("execute", False))
        self.map_name = str(cfg.get("map_name", "") or "")
        self.map_md5 = str(cfg.get("map_md5", "") or "")
        self.allowed_owner = cfg.get("allowed_owner")
        self.min_confidence = float(cfg.get("min_confidence", 0.8))
        self.position_tolerance_m = float(cfg.get("position_tolerance_m", 0.1))
        self.yaw_tolerance_rad = float(cfg.get("yaw_tolerance_rad", 0.1))
        self.poll_interval_s = max(0.1, float(cfg.get("poll_interval_s", 0.5)))
        self.timeout_s = max(0.05, float(cfg.get("timeout_s", 1.0)))
        self.stop_wait_s = max(0.2, float(cfg.get("stop_wait_s", 2.0)))
        self.arrival_grace_s = max(0.0, float(cfg.get("arrival_grace_s", 2.0)))
        self.stopped_speed = float(cfg.get("stopped_speed", DEFAULT_STOPPED_SPEED))
        self.task_states = dict(
            success=int(cfg.get("success_status", 4)),
            failure=int(cfg.get("failure_status", 5)),
            canceled=int(cfg.get("canceled_status", 6)),
            paused=int(cfg.get("paused_status", 3)),
        )

        self.api = SeerTcpApi(self.host, execute=self.execute, timeout_s=self.timeout_s)
        self._queue: "queue.Queue[Optional[Tuple[str, Dict[str, Any]]]]" = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()
        self._motion_lock = threading.Lock()
        self._active: Optional[Dict[str, Any]] = None
        self._goal_poses: Dict[str, Tuple[float, float, float]] = {}
        self._available_stations: List[str] = []
        self._owner = "idle"  # idle | nav | teleop
        self._last_status: Optional[Dict[str, Any]] = None
        self._snapshot: Dict[str, Any] = self._empty_snapshot()

    # ── lifecycle ────────────────────────────────────────────────────

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run, name="lingloong-seer-nav", daemon=True
            )
            self._thread.start()
        logger.info("seer navigation client started (host=%s execute=%s)", self.host, self.execute)

    def stop(self) -> None:
        self._stop_event.set()
        self._queue.put(None)
        thread = self._thread
        if thread is not None:
            thread.join(timeout=max(1.0, self.timeout_s + 0.5))
        with self._lock:
            active = self._active
        if active is not None and self.execute:
            try:
                self.api.request(3003)
            except Exception:
                logger.warning("seer cancel on shutdown failed", exc_info=True)
        logger.info("seer navigation client stopped")

    # ── public commands ──────────────────────────────────────────────

    def submit_goal(self, goal_id: str, station: str) -> None:
        self._require_id(goal_id)
        self._require_station(station)
        self._queue.put(("goal", {"goal_id": goal_id, "station": station}))

    def submit_route(self, goal_id: str, stations: Iterable[str]) -> None:
        self._require_id(goal_id)
        route = [str(s) for s in stations]
        if not 2 <= len(route) <= 16:
            raise ValueError("nav_route must contain 2..16 stations")
        for station in route:
            self._require_station(station)
        self._queue.put(("route", {"goal_id": goal_id, "stations": route}))

    def submit_command(self, goal_id: str, command: str) -> None:
        self._require_id(goal_id)
        cmd = str(command).strip().lower()
        if cmd not in ("cancel", "pause", "resume"):
            raise ValueError(f"unsupported nav_command: {command!r}")
        self._queue.put(("command", {"goal_id": goal_id, "command": cmd}))

    def cancel_and_wait_stopped(self) -> Tuple[bool, str]:
        """Cancel active navigation and wait for a confirmed stop.

        Called on teleop start.  On success the motion owner is ``teleop``.
        """
        with self._motion_lock:
            ok, reason = self._cancel_active(reason="teleop")
            if ok:
                self._set_owner("teleop")
            return ok, reason

    def release_teleop(self) -> None:
        with self._lock:
            if self._owner == "teleop":
                self._owner = "idle"

    def get_navigation_state(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._snapshot)

    # ── worker loop ──────────────────────────────────────────────────

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=self.poll_interval_s)
            except queue.Empty:
                item = None
            if self._stop_event.is_set():
                break
            if item is not None:
                kind, payload = item
                try:
                    if kind == "goal":
                        with self._motion_lock:
                            self._dispatch_goal(payload["goal_id"], payload["station"])
                    elif kind == "route":
                        with self._motion_lock:
                            self._dispatch_route(payload["goal_id"], payload["stations"])
                    elif kind == "command":
                        with self._motion_lock:
                            self._handle_command(payload["goal_id"], payload["command"])
                except Exception as exc:
                    logger.exception("seer navigation command failed")
                    self._reject(str(exc))
            self._poll_status()

    # ── preflight / dispatch ─────────────────────────────────────────

    def _preflight(self) -> Tuple[Dict[str, Any], Dict[str, Dict[str, float]]]:
        info = self.api.request(1000)
        state = self.api.request(1100, {"return_laser": False})
        owner = self.api.request(1060)
        stations_raw = self.api.request(1301).get("stations", [])

        if info.get("current_map") != state.get("current_map"):
            raise SeerError("1000/1100 map identity mismatch")
        if self.map_name and state.get("current_map") != self.map_name:
            raise SeerError(
                f"map name mismatch: {state.get('current_map')} != {self.map_name}"
            )
        if self.map_md5 and state.get("current_map_md5") != self.map_md5:
            raise SeerError(
                "map identity mismatch: "
                f"{state.get('current_map_md5')} != {self.map_md5}"
            )
        if state.get("emergency") is not False or state.get("blocked") is not False:
            raise SeerError("navigation is emergency-stopped or blocked")
        if state.get("errors") or state.get("fatals"):
            raise SeerError("navigation alarms are active")
        confidence = float(state.get("confidence", 0.0) or 0.0)
        if confidence < self.min_confidence:
            raise SeerError(f"localization confidence {confidence:.3f} below threshold")
        if state.get("is_stop") is not True:
            raise SeerError("robot is not stopped")
        for key in ("vx", "vy", "w"):
            if abs(float(state.get(key, 0.0) or 0.0)) > self.stopped_speed:
                raise SeerError(f"robot still moving ({key})")
        if int(state.get("task_status", 0)) not in (
            0,
            self.task_states["success"],
            self.task_states["canceled"],
        ):
            raise SeerError("navigation task is not idle/terminal")

        if owner.get("locked") is not False:
            allowed = self.allowed_owner
            if allowed is None or owner.get("owner") != allowed:
                raise SeerError(
                    f"SEER navigation control is owned by {owner.get('owner')!r}"
                )

        stations: Dict[str, Dict[str, float]] = {}
        for item in stations_raw:
            sid = item.get("id")
            if not sid:
                continue
            stations[str(sid)] = {
                "x": float(item.get("x", 0.0)),
                "y": float(item.get("y", 0.0)),
                "r": float(item.get("r", 0.0)),
            }
        self._goal_poses = {k: (v["x"], v["y"], v["r"]) for k, v in stations.items()}
        self._available_stations = list(stations.keys())
        return state, stations

    def _dispatch_goal(self, goal_id: str, station: str) -> None:
        self._ensure_can_dispatch()
        if self._active is not None:
            ok, reason = self._cancel_active(reason="preempt")
            if not ok:
                raise SeerError(f"cannot preempt active navigation: {reason}")
        state, stations = self._preflight()
        if station not in stations:
            raise SeerError(f"target station {station!r} is absent from 1301")
        task_id = _task_id(goal_id, station, time.time_ns())
        handle = {
            "goal_id": goal_id,
            "task_id": task_id,
            "task_ids": [task_id],
            "target": station,
            "route": [station],
            "segments": None,
            "target_pose": (stations[station]["x"], stations[station]["y"], stations[station]["r"]),
            "state": "dispatching",
        }
        with self._lock:
            self._active = handle
            self._owner = "nav"
            self._snapshot = self._snapshot_from_state(state, handle)
        try:
            self.api.request(
                3051,
                {"source_id": "SELF_POSITION", "id": station, "task_id": task_id},
            )
        except Exception as exc:
            self._reject(f"3051 unconfirmed: {exc}", handle=handle, state="unknown")
            return
        with self._lock:
            handle["state"] = "running"
            self._snapshot = self._snapshot_from_state(state, handle)
        logger.info("seer 3051 dispatched: goal=%s station=%s task=%s", goal_id, station, task_id)

    def _dispatch_route(self, goal_id: str, stations: List[str]) -> None:
        self._ensure_can_dispatch()
        if self._active is not None:
            ok, reason = self._cancel_active(reason="preempt")
            if not ok:
                raise SeerError(f"cannot preempt active navigation: {reason}")
        state, poses = self._preflight()
        if state.get("current_station") != stations[0]:
            raise SeerError(
                "route must start at the current station: "
                f"{state.get('current_station')} != {stations[0]}"
            )
        if len(set(stations[:-1])) != len(stations) - 1 or stations[-1] in stations[1:-1]:
            raise SeerError("route repeats an intermediate station")
        segments = []
        for index, (start, end) in enumerate(zip(stations, stations[1:])):
            if end not in poses:
                raise SeerError(f"route station {end!r} is absent from 1301")
            segments.append(
                {
                    "source_id": start,
                    "id": end,
                    "task_id": _task_id(goal_id, f"{index}:{end}", time.time_ns()),
                }
            )
        last = stations[-1]
        handle = {
            "goal_id": goal_id,
            "task_id": segments[-1]["task_id"],
            "task_ids": [s["task_id"] for s in segments],
            "target": last,
            "route": list(stations),
            "segments": segments,
            "target_pose": (poses[last]["x"], poses[last]["y"], poses[last]["r"]),
            "state": "dispatching",
        }
        with self._lock:
            self._active = handle
            self._owner = "nav"
            self._snapshot = self._snapshot_from_state(state, handle)
        try:
            self.api.request(3066, {"move_task_list": segments})
        except Exception as exc:
            self._reject(f"3066 unconfirmed: {exc}", handle=handle, state="unknown")
            return
        with self._lock:
            handle["state"] = "running"
            self._snapshot = self._snapshot_from_state(state, handle)
        logger.info(
            "seer 3066 dispatched: goal=%s route=%s task=%s",
            goal_id,
            stations,
            handle["task_id"],
        )

    def _handle_command(self, goal_id: str, command: str) -> None:
        with self._lock:
            active = dict(self._active) if self._active else None
        if active is None or active.get("goal_id") != goal_id:
            raise SeerError(f"nav_command {command!r} does not match active goal")
        if command == "cancel":
            ok, reason = self._cancel_active(reason="command")
            if not ok:
                raise SeerError(reason)
            return
        code = 3001 if command == "pause" else 3002
        try:
            self.api.request(code)
        except Exception as exc:
            raise SeerError(f"{command} unconfirmed: {exc}") from exc
        with self._lock:
            active["state"] = "paused" if command == "pause" else "running"
            self._active = active
            if self._last_status is not None:
                self._snapshot = self._snapshot_from_state(self._last_status, active)

    def _ensure_can_dispatch(self) -> None:
        if not self.execute:
            raise PermissionError("navigation execution disabled (nav.execute=false)")
        with self._lock:
            if self._owner == "teleop":
                raise SeerError("teleop owns the chassis motion; refusing navigation")

    # ── status / snapshot ────────────────────────────────────────────

    def _poll_status(self) -> None:
        try:
            state = self.api.request(1100, {"return_laser": False})
        except Exception as exc:
            with self._lock:
                if self._active is not None:
                    self._active["error"] = f"status read failed: {exc}"
                self._snapshot["error"] = f"status read failed: {exc}"
            return

        try:
            stations = self.api.request(1301).get("stations", [])
            ids = [str(s["id"]) for s in stations if s.get("id")]
            with self._lock:
                self._available_stations = ids
        except Exception:
            logger.debug("1301 station refresh failed", exc_info=True)

        with self._lock:
            self._last_status = state
            active = dict(self._active) if self._active else None
        if active is None:
            with self._lock:
                self._snapshot = self._snapshot_from_state(state, None)
            return

        bound = self._is_bound(state, active)
        task_status = int(state.get("task_status", 0))
        now = time.monotonic()
        position_error, yaw_error = self._arrival_errors(state, active)
        stationary = (
            state.get("is_stop") is True
            and all(
                abs(float(state.get(k, 0.0) or 0.0)) <= self.stopped_speed
                for k in ("vx", "vy", "w")
            )
        )
        confidence = float(state.get("confidence", 0.0) or 0.0)
        arrived = (
            bound
            and task_status == self.task_states["success"]
            and state.get("current_station") == active.get("target")
            and stationary
            and position_error <= self.position_tolerance_m
            and yaw_error <= self.yaw_tolerance_rad
            and confidence >= self.min_confidence
        )

        if not bound:
            new_state = "unknown"
            error = "no matching SEER task"
        elif task_status in (1, 2):
            new_state, error = "running", ""
        elif task_status == self.task_states["paused"]:
            new_state, error = "paused", ""
        elif task_status == self.task_states["success"]:
            if arrived:
                new_state, error = "completed", ""
            else:
                with self._lock:
                    success_since = active.get("success_since")
                    if success_since is None:
                        success_since = now
                        active["success_since"] = now
                detail = (
                    f"is_stop={state.get('is_stop')} "
                    f"vx={state.get('vx')} vy={state.get('vy')} w={state.get('w')} "
                    f"position_error={position_error:.3f} "
                    f"yaw_error={yaw_error:.3f} confidence={confidence:.3f}"
                )
                if now - float(success_since) <= self.arrival_grace_s:
                    # SEER reports success while the chassis may still be
                    # decelerating.  Keep the active handle so a later stop/
                    # arrival sample can still turn this into completed.
                    new_state = "running"
                    error = f"task success; waiting for stable arrival ({detail})"
                else:
                    new_state = "failed"
                    error = (
                        "task success but arrival checks did not pass within "
                        f"{self.arrival_grace_s:.1f}s ({detail})"
                    )
        elif task_status == self.task_states["failure"]:
            new_state, error = "failed", "native navigation task failed"
        elif task_status == self.task_states["canceled"]:
            new_state, error = "canceled", ""
        else:
            new_state, error = "unknown", "missing or invalid task status"

        with self._lock:
            if task_status != self.task_states["success"]:
                active["success_since"] = None
            active["state"] = new_state
            active["task_status"] = task_status
            active["arrived"] = arrived
            active["position_error_m"] = position_error
            active["yaw_error_rad"] = yaw_error
            active["error"] = error
            self._active = active
            self._snapshot = self._snapshot_from_state(state, active)
            if new_state in ("completed", "failed", "canceled"):
                self._active = None
                if self._owner == "nav":
                    self._owner = "idle"

    def _is_bound(self, state: Mapping[str, Any], active: Mapping[str, Any]) -> bool:
        if active.get("segments"):
            return any(
                state.get("task_id") == seg.get("task_id")
                and state.get("target_id") == seg.get("id")
                for seg in active["segments"]
            )
        return (
            state.get("task_id") == active.get("task_id")
            and state.get("target_id") == active.get("target")
        )

    def _arrival_errors(
        self, state: Mapping[str, Any], active: Mapping[str, Any]
    ) -> Tuple[float, float]:
        target = active.get("target_pose")
        if not target:
            return float("inf"), float("inf")
        try:
            dx = float(state.get("x", 0.0)) - float(target[0])
            dy = float(state.get("y", 0.0)) - float(target[1])
            yaw = _angle_error(float(state.get("angle", 0.0)), float(target[2]))
            return math.hypot(dx, dy), yaw
        except (TypeError, ValueError):
            return float("inf"), float("inf")

    def _cancel_active(self, *, reason: str) -> Tuple[bool, str]:
        with self._lock:
            active = dict(self._active) if self._active else None
        if active is None:
            self._set_owner("idle")
            return True, "no active navigation"
        if not self.execute:
            return False, "nav.execute=false; cannot cancel"
        try:
            self.api.request(3003)
        except Exception as exc:
            return False, f"3003 cancel unconfirmed: {exc}"

        deadline = time.monotonic() + self.stop_wait_s
        while time.monotonic() < deadline:
            try:
                state = self.api.request(1100, {"return_laser": False})
            except Exception as exc:
                logger.warning("status read during cancel failed: %s", exc)
                time.sleep(0.1)
                continue
            task_status = int(state.get("task_status", 0))
            stationary = (
                state.get("is_stop") is True
                and all(
                    abs(float(state.get(k, 0.0) or 0.0)) <= self.stopped_speed
                    for k in ("vx", "vy", "w")
                )
            )
            if stationary and task_status in (
                0,
                self.task_states["success"],
                self.task_states["failure"],
                self.task_states["canceled"],
            ):
                with self._lock:
                    active["state"] = "canceled"
                    active["task_status"] = task_status
                    active["arrived"] = False
                    active["error"] = ""
                    self._active = None
                    self._snapshot = self._snapshot_from_state(state, active)
                    if self._owner == "nav":
                        self._owner = "idle"
                return True, "stopped"
            time.sleep(0.1)
        with self._lock:
            active["state"] = "unknown"
            active["error"] = "cancel requested but stop not confirmed"
            self._active = active
            self._snapshot = self._snapshot_from_state(
                self._last_status or {}, active
            )
        return False, "cancel requested but stop not confirmed"

    def _set_owner(self, owner: str) -> None:
        with self._lock:
            self._owner = owner

    # ── snapshots ────────────────────────────────────────────────────

    def _empty_snapshot(self) -> Dict[str, Any]:
        return {
            "timestamp": int(time.time() * 1000),
            "source": "seer",
            "goal_id": "",
            "task_id": "",
            "state": "unknown",
            "target": "",
            "route": [],
            "task_status": 0,
            "current_station": "",
            "arrived": False,
            "position_error_m": 0.0,
            "yaw_error_rad": 0.0,
            "error": "",
            "current_pose": [0.0] * 7,
            "target_pose": [0.0] * 7,
            "confidence": 0.0,
            "map_name": "",
            "map_md5": "",
            "available_stations": [],
            "is_stop": False,
            "vx": 0.0,
            "vy": 0.0,
            "w": 0.0,
        }

    def _snapshot_from_state(
        self, state: Mapping[str, Any], active: Optional[Mapping[str, Any]]
    ) -> Dict[str, Any]:
        confidence = float(state.get("confidence", 0.0) or 0.0)
        current_pose = _pose7(
            float(state.get("x", 0.0) or 0.0),
            float(state.get("y", 0.0) or 0.0),
            float(state.get("angle", 0.0) or 0.0),
        )
        target = active.get("target") if active else ""
        target_pose = (
            _pose7(*active["target_pose"]) if active and active.get("target_pose") else [0.0] * 7
        )
        return {
            "timestamp": int(time.time() * 1000),
            "source": "seer",
            "goal_id": str(active.get("goal_id", "")) if active else "",
            "task_id": str(active.get("task_id", "")) if active else "",
            "state": str(active.get("state", "idle")) if active else "idle",
            "target": str(target or ""),
            "route": list(active.get("route", [])) if active else [],
            "task_status": int(state.get("task_status", 0) or 0),
            "current_station": str(state.get("current_station", "") or ""),
            "arrived": bool(active.get("arrived", False)) if active else False,
            "position_error_m": float(active.get("position_error_m", 0.0)) if active else 0.0,
            "yaw_error_rad": float(active.get("yaw_error_rad", 0.0)) if active else 0.0,
            "error": str(active.get("error", "")) if active else "",
            "current_pose": current_pose,
            "target_pose": target_pose,
            "confidence": confidence,
            "map_name": str(state.get("current_map", "") or ""),
            "map_md5": str(state.get("current_map_md5", "") or ""),
            "available_stations": list(self._available_stations),
            "is_stop": state.get("is_stop") is True,
            "vx": float(state.get("vx", 0.0) or 0.0),
            "vy": float(state.get("vy", 0.0) or 0.0),
            "w": float(state.get("w", 0.0) or 0.0),
        }

    def _reject(
        self,
        reason: str,
        *,
        handle: Optional[Dict[str, Any]] = None,
        state: str = "rejected",
    ) -> None:
        with self._lock:
            active = handle or (dict(self._active) if self._active else None)
            if active is not None:
                active["state"] = state
                active["error"] = reason
                active["arrived"] = False
            base = self._last_status or {}
            snapshot = self._snapshot_from_state(base, active)
            snapshot["state"] = state
            snapshot["error"] = reason
            self._snapshot = snapshot
            if state in ("rejected", "failed", "canceled"):
                self._active = None
                if self._owner == "nav":
                    self._owner = "idle"
        logger.warning("seer navigation %s: %s", state, reason)

    @staticmethod
    def _require_id(goal_id: str) -> None:
        if not isinstance(goal_id, str) or not goal_id.strip():
            raise ValueError("nav_goal_id must be a non-empty string")

    @staticmethod
    def _require_station(station: str) -> None:
        if not isinstance(station, str) or not station.strip():
            raise ValueError("station must be a non-empty string")
