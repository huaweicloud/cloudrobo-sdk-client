"""Single-use local receiver for the CloudRobo fixed L1 standing skill."""

from __future__ import annotations

import json
import logging
import math
import os
import secrets
import threading
import time

from cloudrobo_r2c import cloudroboclient
from cloudrobo_r2c.sync_client import SyncRobotClient

from .adapter import GenisomL1Adapter
from .udp_backend import FEEDBACK_MAX_AGE, STANDING

log = logging.getLogger(__name__)
STAND = "genisom_stand_once_v1"
READY = "genisom_stand_ready_v1"
START_MODES = {2, 7}  # SIT_DOWN and INIT, both tested starting states.
REPLY_MAX_AGE = 3.0


def foreground_tty():
    try:
        return os.isatty(0) and os.tcgetpgrp(0) == os.getpgrp()
    except OSError:
        return False


def _wire_value(actions):
    joints = actions.joint_states
    eff = actions.end_effector_states
    pos = joints.position
    if (
        actions.chunk_size != 1
        or joints.names != [STAND]
        or len(pos) != 1
        or not isinstance(pos[0], list)
        or len(pos[0]) != 1
        or any(
            (
                joints.velocity,
                joints.torque,
                eff.names,
                eff.position,
                eff.velocity,
                eff.torque,
                actions.end_effector_poses,
                actions.extensions,
                actions.localization.odom_pose,
                actions.localization.map_pose,
            )
        )
    ):
        return -1
    value = pos[0][0]
    return int(value) if type(value) in (int, float) and value in (0, 1) else -1


class StandClient(SyncRobotClient):
    """SDK 0.2.8 strips the full chunk at step extraction. Validate it first."""

    def _extract_action_step(self, actions, index):
        step = super()._extract_action_step(actions, index)
        step["stand_wire_value"] = _wire_value(actions) if index == 0 else -1
        return step


def run_cloud_client(argv):
    # Keep the SDK's bundle, Zenoh forwarding, event reporting and cleanup.
    # Only the standalone 'stand' CLI process installs this client factory.
    build = cloudroboclient.build_sync_robot_client
    cloudroboclient.build_sync_robot_client = StandClient.from_config
    try:
        cloudroboclient.main(argv)
    finally:
        cloudroboclient.build_sync_robot_client = build


def _healthy(state, now):
    rx = state.get("feedback_rx_mono")
    odom = state.get("odom_rx_mono")
    # A missing optional Logitech gamepad is reported even while the original
    # handheld remote and firmware remain available. Preserve it in telemetry.
    faults = state.get("faults", [])
    peripheral_only = isinstance(faults, list) and all(
        isinstance(fault, dict)
        and (
            fault.get("level"),
            fault.get("module"),
            fault.get("submodule"),
            fault.get("error_code"),
        )
        == ("warn", "app", "logitech_connect", 8194)
        for fault in faults
    )
    return (
        state.get("connected") is True
        and peripheral_only
        and all(type(t) in (float, int) and 0 <= now - t < FEEDBACK_MAX_AGE for t in (rx, odom))
    )


def _stationary(state):
    velocity = state.get("body_velocity")
    return (
        isinstance(velocity, list)
        and len(velocity) == 3
        and all(type(v) in (int, float) and math.isfinite(v) for v in velocity)
        and math.hypot(*velocity) <= 0.02
    )


class StandAdapter(GenisomL1Adapter):
    def __init__(self, config):
        super().__init__({**config, "allow_special": False, "allow_full_input": False})
        if (
            self.allow_motion
            and self.kind == "native"
            and (config.get("stand_local_approved") is not True or not foreground_tty())
        ):
            raise ValueError("Single stand requires local foreground approval")
        # A fresh session cannot accept a retained reply to another run's id.
        self._next_id = secrets.randbits(42) + 1
        self._reference = None
        self.phase = "waiting"
        self.reason = ""
        self.action_id = None
        self._owns = False
        self._deadline = 0.0
        self._issued_rx = None
        self._last_pair = None
        self._samples = 0
        self._first_rx = None
        self._quit = threading.Event()
        self._thread = None

    def connect(self):
        with self.lock:
            if self.started:
                return
            if self._quit.is_set():
                raise RuntimeError("Open a new locally approved session after disconnect")
            super().connect()
            if self.allow_motion:
                self._thread = threading.Thread(
                    target=self._watch, name="L1-stand-once", daemon=True
                )
                self._thread.start()

    def _finish(self, phase, reason):
        self.phase, self.reason = phase, reason
        self._reference = None
        self.armed = False
        log.info("STAND %s id=%s %s", phase, self.action_id, reason)
        if self._owns:
            self._owns = False
            self.backend.request("stop")

    def _advance(self, state, now):
        if self.phase not in ("acquiring", "standing"):
            return
        if (
            now >= self._deadline
            or not _healthy(state, now)
            or state.get("arm_requested") is not True
            or (self.kind == "native" and not foreground_tty())
        ):
            self._finish("aborted", "feedback, control or timeout")
            return
        mode = state.get("control_mode")
        if self.phase == "acquiring":
            if mode not in START_MODES or not _stationary(state):
                self._finish("aborted", "initial posture changed")
            elif (
                state.get("is_sdk_mode") is True and state.get("feedback_rx_mono") > self._issued_rx
            ):
                self.armed = True
                self.phase, self._deadline = "standing", now + 12.0
                self._issued_rx = now
                self.backend.request("oem_command", name="stand_up")
                log.info("STAND issued id=%s; waiting for fresh firmware feedback", self.action_id)
            return
        if state.get("is_sdk_mode") is not True or mode in (3, 4):
            self._finish("aborted", "firmware control lost or locked")
            return
        if mode not in STANDING or not _stationary(state):
            self._last_pair, self._samples, self._first_rx = None, 0, None
            return
        pair = (state["feedback_rx_mono"], state["odom_rx_mono"])
        if min(pair) <= self._issued_rx or (
            self._last_pair is not None and any(v <= last for v, last in zip(pair, self._last_pair))
        ):
            return
        self._last_pair = pair
        self._samples += 1
        self._first_rx = self._first_rx if self._first_rx is not None else min(pair)
        if self._samples >= 3 and min(pair) - self._first_rx >= 0.2:
            self._finish("confirmed", f"firmware mode {mode}; fresh stationary odometry")

    def get_observation(self):
        with self.lock:
            state = super().get_observation()
            now = time.monotonic()
            ready = (
                self.phase == "waiting"
                and _healthy(state, now)
                and _stationary(state)
                and state.get("control_mode") in START_MODES
            )
            obs_id = self._next_id
            self._next_id += 1
            self._reference = (obs_id, now) if ready else None
            state.update(
                stand_observation_id=obs_id,
                stand_ready=[float(ready)],
                stand_phase=self.phase,
                stand_reason=self.reason,
                stand_action_id=self.action_id,
            )
            state.pop("status_json")
            state["status_json"] = json.dumps(state, allow_nan=False, separators=(",", ":"))
            return state

    def send_action(self, command):
        with self.lock:
            if not self.started or self._quit.is_set():
                raise RuntimeError("Single stand receiver is disconnected")
            value = command.get("stand_wire_value")
            if (
                set(command) != {"id", "timestamp", "stand_wire_value"}
                or type(value) is not int
                or value not in (0, 1)
            ):
                raise ValueError("Only the exact single-step standing skill response is supported")
            if value == 0 or self.phase != "waiting":
                return
            if not self.allow_motion or (self.kind == "native" and not foreground_tty()):
                raise RuntimeError("Single stand is read-only")
            obs_id, stamp = command["id"], command["timestamp"]
            now = time.monotonic()
            if (
                not self._reference
                or type(obs_id) is not int
                or obs_id != self._reference[0]
                or not 0 <= now - self._reference[1] <= REPLY_MAX_AGE
                or type(stamp) is not int
                or not -500 <= time.time_ns() // 1_000_000 - stamp <= 3000
            ):
                raise ValueError("Unpaired or stale stand reply")
            self._reference = None
            self.action_id = obs_id
            try:
                state = self.backend.request("status")
                now = time.monotonic()
                if (
                    not _healthy(state, now)
                    or not _stationary(state)
                    or state.get("control_mode") not in START_MODES
                ):
                    self._finish("aborted", "initial posture or feedback changed")
                    return
                self.phase, self._owns, self._deadline = "acquiring", True, now + 3.0
                self._issued_rx = state["feedback_rx_mono"]
                self.backend.request("arm")
                log.info("STAND accepted id=%s, requesting SDK control", obs_id)
            except Exception:
                self._finish("aborted", "backend request failed")
                raise

    def _watch(self):
        while not self._quit.wait(0.05):
            with self.lock:
                if self.phase not in ("acquiring", "standing") or self._quit.is_set():
                    continue
                try:
                    self._advance(self.backend.request("status"), time.monotonic())
                except Exception:
                    log.exception("Single stand backend failed")
                    self._finish("aborted", "backend error")
                    return

    def disconnect(self):
        self._quit.set()
        with self.lock:
            try:
                if self.phase in ("acquiring", "standing"):
                    self._finish("aborted", "disconnected")
            finally:
                super().disconnect()
        if self._thread:
            self._thread.join()


def create_adapter(config, **_):
    return StandAdapter(config)
