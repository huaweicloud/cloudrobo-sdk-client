"""R2C hardware plugin for L1 telemetry and bounded base motion."""

from __future__ import annotations

import json
import math
import os
import threading
import time
from collections.abc import Mapping
from typing import Any

from cloudrobo_r2c.core.interfaces import IRobotHardwareAdapter

from .backend import NativeBackend, SimBackend
from .sensors import NavigationSensors

MAX_AXIS = 0.20
MAX_DURATION_S = 0.4
OEM_COMMANDS = frozenset(
    {
        "emergency_stop",
        "stand_up",
        "sit_down",
        "move_mode",
        "balance_stand_mode",
        "lock_mode",
        "slow_speed",
        "normal_speed",
        "fast_speed",
        "jump",
        "forward_jump",
        "back_flip",
        "greet",
        "two_leg_stand",
        "crawl_forward",
        "climbing_high_platform",
        "hand_stand",
        "unload_squat",
        "enter_lab_mode",
        "exit_lab_mode",
        "enter_entertainment_mode",
        "exit_entertainment_mode",
        "remote_control_right",
        "sdk_control_right",
        "roamerx_control_right",
        "general_sdk_control_right",
    }
)
RESTRICTED_COMMANDS = frozenset(
    {
        "jump",
        "forward_jump",
        "back_flip",
        "greet",
        "two_leg_stand",
        "crawl_forward",
        "climbing_high_platform",
        "hand_stand",
        "unload_squat",
        "enter_lab_mode",
        "enter_entertainment_mode",
    }
)


def validate_twist(values: Any) -> tuple[float, float, float, float]:
    try:
        if isinstance(values, (str, bytes, Mapping)):
            raise ValueError
        parts = tuple(values)
        if len(parts) != 4 or any(isinstance(x, (bool, str, bytes)) for x in parts):
            raise ValueError
        forward, lateral, yaw, duration = map(float, parts)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            "Twist requires four finite numbers [forward, lateral, yaw, duration_s]"
        ) from exc
    if not all(math.isfinite(x) and abs(x) <= MAX_AXIS for x in (forward, lateral, yaw)):
        raise ValueError(f"Absolute value of each normalized axis must be <= {MAX_AXIS}")
    if not 0 < duration <= MAX_DURATION_S:
        raise ValueError(f"Duration must be > 0 and <= {MAX_DURATION_S} s")
    return forward, lateral, yaw, duration


def validate_remote_input(values: Any) -> tuple[list[float], list[float], float]:
    try:
        if isinstance(values, (str, bytes, Mapping)):
            raise ValueError
        parts = tuple(values)
        if len(parts) != 19 or any(isinstance(x, (bool, str, bytes)) for x in parts):
            raise ValueError
        axes = list(map(float, parts[:4]))
        buttons = list(map(float, parts[4:18]))
        duration = float(parts[18])
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Remote input requires four axes, 14 buttons and a duration") from exc
    if not all(math.isfinite(value) and -1 <= value <= 1 for value in axes):
        raise ValueError("Remote axes must be finite and in [-1, 1]")
    if not all(value in (0, 1) for value in buttons):
        raise ValueError("Remote buttons must each be 0 or 1")
    if not 0 < duration <= MAX_DURATION_S:
        raise ValueError(f"Duration must be > 0 and <= {MAX_DURATION_S} s")
    return axes, buttons, duration


class GenisomL1Adapter(IRobotHardwareAdapter):
    def __init__(self, config: Mapping[str, Any]) -> None:
        self.kind = config.get("backend", "native")
        if self.kind not in ("native", "sim"):
            raise ValueError(f"Unsupported Genisom L1 backend: {self.kind}")
        self.allow_motion = config.get("allow_motion") is True and (
            self.kind == "sim" or os.environ.get("GENISOM_L1_ENABLE_MOTION") == "1"
        )
        self.allow_special = (
            self.allow_motion
            and config.get("allow_special") is True
            and (self.kind == "sim" or os.environ.get("GENISOM_L1_ENABLE_SPECIAL") == "1")
        )
        self.allow_full_input = (
            self.allow_motion
            and config.get("allow_full_input") is True
            and (self.kind == "sim" or os.environ.get("GENISOM_L1_ENABLE_FULL_INPUT") == "1")
        )
        if self.kind == "sim":
            self.backend = SimBackend()
        else:
            host = config.get("host") or os.environ.get("GENISOM_L1_HOST")
            if not isinstance(host, str) or not host.strip():
                raise ValueError(
                    "Set hardware.config.host or GENISOM_L1_HOST for the real L1 device"
                )
            self.backend = NativeBackend(
                host.strip(),
                int(config.get("send_port", 8081)),
                int(config.get("recv_port", 8080)),
                self.allow_motion,
                self.allow_special,
                self.allow_full_input,
            )
        self.lock = threading.RLock()
        self.started = False
        self.armed = False
        sensor_config = config.get("navigation_sensors")
        self.sensors = NavigationSensors(sensor_config) if sensor_config is not None else None

    def connect(self) -> None:
        with self.lock:
            if not self.started:
                self.backend.start()
                if self.sensors is not None:
                    try:
                        self.sensors.start()
                    except Exception:
                        self.backend.close()
                        raise
                self.started = True

    def disconnect(self) -> None:
        with self.lock:
            self.armed = False
            self.started = False
            try:
                self.backend.close()
            finally:
                if self.sensors is not None:
                    self.sensors.close()

    def get_latest_frame(self, camera_id: str):
        """R2C ICameraFrameSource returns a private BGR copy for LiveKit."""
        frame = self.sensors.frame() if self.sensors is not None and camera_id == "front" else None
        return frame.bgr.copy() if frame is not None else None

    def get_latest_timestamp(self, camera_id: str) -> float:
        frame = self.sensors.frame() if self.sensors is not None and camera_id == "front" else None
        return frame.monotonic_s if frame is not None else 0.0

    def get_observation(self) -> dict[str, Any]:
        with self.lock:
            if not self.started:
                raise RuntimeError("Genisom L1 adapter is disconnected")
            state = self.backend.request("status")
            if state.get("connected") is not True or (
                self.kind == "native" and state.get("arm_requested") is not True
            ):
                self.armed = False
            state.update(backend=self.kind, armed=self.armed and state.get("is_sdk_mode") is True)
            state["status_json"] = json.dumps(state, allow_nan=False, separators=(",", ":"))
            if self.sensors is not None:
                state.update(self.sensors.observation_fields(state))
            return state

    def send_action(self, command: Mapping[str, Any]) -> None:
        primitive, twist = command.get("primitive"), command.get("twist")
        remote = command.get("remote")
        not_after = command.get("deadline_monotonic_ns")
        inputs = sum(value is not None for value in (primitive, twist, remote))
        if not_after is not None and remote is None:
            raise ValueError("A monotonic cutoff requires a raw remote input")
        if inputs == 0:
            return
        if inputs != 1:
            raise ValueError("Send exactly one Genisom L1 action extension")
        with self.lock:
            if not self.started:
                raise RuntimeError("Genisom L1 adapter is disconnected")
            if primitive == "stop":
                self.armed = False
                self.backend.request("stop")
                return
            if not self.allow_motion:
                raise RuntimeError("Genisom L1 motion is disabled")
            stamp = command.get("timestamp")
            now = time.time_ns() // 1_000_000
            if type(stamp) is not int or not -500 <= now - stamp <= 1500:
                raise ValueError("Genisom L1 action timestamp must be recent epoch milliseconds")
            if primitive in ("arm", "sdk_control_right"):
                self.backend.request("arm")
                self.armed = True
                return
            if not self.armed:
                raise RuntimeError("Genisom L1 is not armed in this session")
            if primitive is not None:
                if not isinstance(primitive, str) or primitive not in OEM_COMMANDS:
                    raise ValueError(f"Unsupported Genisom L1 primitive: {primitive!r}")
                if primitive in RESTRICTED_COMMANDS and not self.allow_special:
                    raise RuntimeError("Genisom L1 special actions are disabled")
                self.backend.request("oem_command", name=primitive)
                if primitive in {
                    "remote_control_right",
                    "roamerx_control_right",
                    "general_sdk_control_right",
                    "emergency_stop",
                }:
                    self.armed = False
                return
            if remote is not None:
                if not self.allow_full_input:
                    raise RuntimeError("Genisom L1 full remote input is disabled")
                axes, buttons, duration = validate_remote_input(remote)
                fields: dict[str, Any] = {"axes": axes, "buttons": buttons, "duration_s": duration}
                if not_after is not None:
                    if (
                        not isinstance(not_after, str)
                        or not 1 <= len(not_after) <= 19
                        or not not_after.isascii()
                        or not not_after.isdecimal()
                    ):
                        raise ValueError(
                            "Monotonic cutoff must be an ASCII decimal nanosecond string"
                        )
                    deadline_ns = int(not_after)
                    remaining_ns = deadline_ns - time.monotonic_ns()
                    if not 0 < remaining_ns <= 1_000_000_000:
                        raise ValueError(
                            "Monotonic cutoff is expired or more than one second ahead"
                        )
                    fields["deadline_monotonic_ns"] = deadline_ns
                self.backend.request("remote_input", **fields)
                return
            forward, lateral, yaw, duration = validate_twist(twist)
            self.backend.request(
                "drive",
                forward=forward,
                lateral=lateral,
                yaw=yaw,
                duration_s=duration,
            )


def create_adapter(config: Mapping[str, Any], **_: Any) -> GenisomL1Adapter:
    return GenisomL1Adapter(config)
