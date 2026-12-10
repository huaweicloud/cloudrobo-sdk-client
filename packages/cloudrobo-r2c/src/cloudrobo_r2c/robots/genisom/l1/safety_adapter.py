"""Device-side enforcement of one locally reviewed L1 posture sequence."""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections.abc import Mapping

from cloudrobo_r2c.core.internal.helpers import next_global_observation_id

from .adapter import GenisomL1Adapter
from .safety_plan import load_signed_plan

log = logging.getLogger(__name__)


class SafetyAdapter(GenisomL1Adapter):
    def __init__(self, config: Mapping) -> None:
        super().__init__({**config, "allow_special": False, "allow_full_input": False})
        manifest = config.get("safety_manifest")
        self.plan = None
        if manifest:
            identity = (config.get("safety_project_id"), config.get("safety_device_id"))
            if not all(isinstance(v, str) and v.strip() for v in identity):
                raise ValueError(
                    "Safety review requires the configured project and device identifiers"
                )
            self.plan = load_signed_plan(manifest, *identity)
        if self.allow_motion and self.plan is None:
            raise ValueError("Safety execution requires the local signed posture manifest")
        self.rounds = config.get("safety_rounds", 1)
        self.timeout = config.get("safety_timeout_s", 30.0)
        if type(self.rounds) is not int or self.rounds < 1:
            raise ValueError("safety_rounds must be a positive integer")
        if (
            type(self.timeout) not in (int, float)
            or not math.isfinite(self.timeout)
            or self.timeout <= 0
        ):
            raise ValueError("safety_timeout_s must be positive finite seconds")
        if self.plan and any(step.min_hold_s >= self.timeout for step in self.plan.steps):
            raise ValueError("safety_timeout_s must allow the longest signed settling interval")
        self.limit = self.rounds * len(self.plan.steps) if self.plan else 0
        self._quit = threading.Event()
        self._thread = None
        self._reset_session()

    def _reset_session(self):
        self.index = 0
        self.phase = "ready"
        self._pending = None
        self._steady_since = None
        self._deadline = None
        self._owns_control = False
        self._last_id = None
        self._id_at = 0.0

    def connect(self):
        with self.lock:
            if self.started:
                return
            super().connect()
            self._reset_session()
            self._quit.clear()
            if self.allow_motion:
                self._thread = threading.Thread(
                    target=self._watchdog, name="L1-posture-review", daemon=True
                )
                self._thread.start()

    def _release(self):
        self._deadline = None
        owned = self._owns_control
        self._owns_control = False
        self.armed = False
        if owned:
            self.backend.request("stop")

    def _abort(self, reason):
        self.phase = "aborted"
        self._pending = None
        self._steady_since = None
        log.warning("SAFETY STOP %s (confirmed=%d)", reason, self.index)
        self._release()

    def _advance(self, state, now):
        if self._deadline is None:
            return
        if now >= self._deadline or state.get("connected") is not True:
            self._abort("feedback lost or phase timeout")
            return
        sdk_mode = state.get("is_sdk_mode") is True
        if self.kind == "native" and self._owns_control and state.get("arm_requested") is not True:
            self._abort("local arming request lost")
            return
        if self.phase == "acquiring":
            if sdk_mode:
                self.phase = "ready"
                self.armed = True
            return
        if self._owns_control and not sdk_mode:
            self._abort("SDK control lost")
            return
        if self._pending is None:
            return
        if state.get("control_mode") not in self._pending.expected_modes:
            self._steady_since = None
            return
        if self._steady_since is None:
            self._steady_since = now
        if now - self._steady_since < self._pending.min_hold_s:
            return
        self.index += 1
        log.info(
            "SAFETY CONFIRMED %s mode=%s step=%s/%s",
            self._pending.label,
            state["control_mode"],
            self.index,
            self.limit,
        )
        self._pending = None
        self._steady_since = None
        self.phase = "ready" if self.index < self.limit or self._owns_control else "complete"
        self._deadline = now + self.timeout if self.phase != "complete" else None

    def get_observation(self):
        with self.lock:
            state = super().get_observation()
            self._advance(state, time.monotonic())
            self._last_id = next_global_observation_id()
            self._id_at = time.monotonic()
            state.update(
                armed=self.armed and state.get("is_sdk_mode") is True,
                safety_observation_id=self._last_id,
                safety_manifest_sha256=self.plan.digest if self.plan else None,
                safety_phase=self.phase,
                safety_index=self.index,
                safety_ready=self.phase in ("ready", "complete"),
            )
            state.pop("status_json")
            state["status_json"] = json.dumps(state, allow_nan=False, separators=(",", ":"))
            return state

    def send_action(self, command: Mapping):
        with self.lock:
            if not self.started or self._quit.is_set():
                raise RuntimeError("Safety adapter is disconnected")
            value, label = command.get("primitive"), command.get("review_action_id")
            if value == "stop" and (command.get("id") == -1 or label == "interrupt"):
                self._abort("interrupt")
                return
            try:
                if any(
                    command.get(k) is not None
                    for k in ("twist", "remote", "vln_action", "deadline_monotonic_ns")
                ):
                    raise ValueError("Safety review accepts only signed posture primitives")
                if value is None:  # Waiting/marker responses carry no actuator command.
                    return
                if not self.allow_motion or self.phase == "aborted":
                    raise ValueError("Safety execution is disabled")
                if command.get("review_sha256") != self.plan.digest:
                    raise ValueError("Cloud and local posture manifests differ")
                now = time.monotonic()
                stamp = command.get("timestamp")
                if (
                    type(command.get("id")) is not int
                    or command["id"] != self._last_id
                    or now - self._id_at > 1.5
                    or type(stamp) is not int
                    or not -500 <= time.time_ns() // 1_000_000 - stamp <= 1500
                ):
                    raise ValueError("Stale or unpaired safety action")
                self._last_id = None
                state = self.backend.request("status")
                self._advance(state, time.monotonic())
                if self.phase != "ready" or state.get("connected") is not True:
                    raise ValueError(
                        "Safety sequence unavailable or previous posture still settling"
                    )
                if value == "stop" and label == "release" and self.index == self.limit:
                    self._release()
                    self.phase = "complete"
                    return
                if self.index == self.limit:
                    raise ValueError("Posture sequence is complete")
                step = self.plan.steps[self.index % len(self.plan.steps)]
                if state.get("control_mode") not in step.initial_modes:
                    raise ValueError("Robot is outside the signed initial modes")
                if (
                    value == "arm"
                    and label == "acquire"
                    and not self._owns_control
                    and step.value != "stop"
                ):
                    self.phase = "acquiring"
                    self._deadline = time.monotonic() + self.timeout
                    self._owns_control = True
                    self.backend.request("arm")
                    return
                if (label, value) != (step.label, step.value):
                    raise ValueError("Unexpected safety action or sequence order")
                if value == "stop":
                    self._release()
                elif self._owns_control and self.armed and state.get("is_sdk_mode") is True:
                    self.backend.request("oem_command", name=value)
                else:
                    raise ValueError("Signed action requires confirmed local SDK control")
                self._pending = step
                self._steady_since = None
                self.phase = "settling"
                self._deadline = time.monotonic() + self.timeout
                log.info(
                    "SAFETY ISSUED %s (%s), awaiting %s", step.label, value, step.expected_modes
                )
            except Exception as exc:
                self._abort(str(exc))
                raise

    def _watchdog(self):
        while not self._quit.wait(0.05):
            with self.lock:
                if self._deadline is None or self._quit.is_set():
                    continue
                try:
                    self._advance(self.backend.request("status"), time.monotonic())
                except Exception:
                    self._abort("backend error")
                    return

    def disconnect(self):
        self._quit.set()
        with self.lock:
            try:
                self._release()
            finally:
                super().disconnect()
        if self._thread is not None:
            self._thread.join()
            self._thread = None


def create_adapter(config: Mapping, **_) -> SafetyAdapter:
    return SafetyAdapter(config)
