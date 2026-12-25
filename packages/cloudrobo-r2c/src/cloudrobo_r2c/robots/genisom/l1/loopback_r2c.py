"""Check the Genisom R2C adapter over loopback Zenoh."""

from __future__ import annotations

import argparse
import json
import math
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from typing import Callable, Iterator
from unittest.mock import Mock, patch
from uuid import uuid4

import numpy as np
import yaml

from cloudrobo_r2c.client import R2CClient
from cloudrobo_r2c.client.session import R2CSession
from cloudrobo_r2c.cloudroboclient import main as edge_main
from cloudrobo_r2c.common.config import ClientConfig
from cloudrobo_r2c.common.models import Actions, ExtensionValue, Observations
from cloudrobo_r2c.robots.genisom.l1 import CONFIG_DIR
from cloudrobo_r2c.transport.zenoh import ZenohTransport

SIM_CONFIG = CONFIG_DIR / "genisom_l1_sim.yaml"
NATIVE_CONFIG = CONFIG_DIR / "genisom_l1.yaml"
CLOUD_MAPPING = CONFIG_DIR / "genisom_l1_cloud_mapping.yaml"
CLOUD_SIM_PROFILE = "sim-cloud-model"
KEYBOARD_SIM_PROFILE = "sim-keyboard"
KEYBOARD_NATIVE_PROFILE = "native-keyboard"
KEYBOARD_PROFILES = {KEYBOARD_SIM_PROFILE, KEYBOARD_NATIVE_PROFILE}
SIM_PROFILES = {"sim", CLOUD_SIM_PROFILE, KEYBOARD_SIM_PROFILE, "sim-direction-hold"}
LOOPBACK = "127.0.0.1"
MOTION_ENV = "GENISOM_L1_ENABLE_MOTION"
FULL_INPUT_ENV = "GENISOM_L1_ENABLE_FULL_INPUT"
ESTOP_ENV = "GENISOM_L1_ENABLE_ESTOP"
STATUS_FIELD = "genisom_l1_status"
PRIMITIVE_FIELD = "genisom_l1_primitive"
TWIST_FIELD = "genisom_l1_twist"
REMOTE_FIELD = "genisom_l1_remote"
NOT_AFTER_FIELD = "genisom_l1_not_after_ns"
TEST_TWIST = (0.04, -0.015, 0.05, 0.25)
NATIVE_JOG_MAGNITUDE = 0.08
NATIVE_JOG_DURATION_S = 0.25
HOLD_MAGNITUDE = 0.5
HOLD_DURATION_S = 1.0
HOLD_LEASE_S = 0.25
JOG_AXES = {
    "forward": (NATIVE_JOG_MAGNITUDE, 0.0, 0.0),
    "backward": (-NATIVE_JOG_MAGNITUDE, 0.0, 0.0),
    "left": (0.0, NATIVE_JOG_MAGNITUDE, 0.0),
    "right": (0.0, -NATIVE_JOG_MAGNITUDE, 0.0),
    "turn-left": (0.0, 0.0, NATIVE_JOG_MAGNITUDE),
    "turn-right": (0.0, 0.0, -NATIVE_JOG_MAGNITUDE),
}
MOTION_MODES = {1, 5, 6}  # OEM STAND_UP, MOVE_MODE and BALANCE_STAND
STANDING_MODES = {1, 6}
SEATED_MODE = 2
ESTOP_MODE = 4
MOVE_MODE = 5
STABLE_SEATED_SAMPLES = 3
MOVE_SAMPLES_FOR_CONFIRMATION = 3
OPERATOR_CONFIRMATION_TIMEOUT_S = 30.0
STAND_JOG_MODES = STANDING_MODES | {SEATED_MODE, 5}  # SDK handoff can report MOVE_MODE at rest.
HOLD_PROFILES = {"native-direction-hold", "sim-direction-hold"}
FULL_INPUT_PROFILES = HOLD_PROFILES | KEYBOARD_PROFILES
LOWER_PROFILE = "native-lower-for-estop"
ESTOP_PROFILE = "native-estop-at-rest"
SHUTDOWN_PROFILES = {LOWER_PROFILE, ESTOP_PROFILE}
NATIVE_MOTION_PROFILES = {
    "native-jog",
    "native-stand-jog",
    "native-posture-cycle",
    "native-direction-hold",
    KEYBOARD_NATIVE_PROFILE,
} | SHUTDOWN_PROFILES
SDK_FUNCTION_MODE = 3
ZERO = (0.0, 0.0, 0.0)
SimActionPublisher = Callable[[Observations, str, ExtensionValue], None]


def require_motion_opt_in() -> None:
    if os.environ.get(MOTION_ENV) != "1":
        raise RuntimeError(f"Set {MOTION_ENV}=1 for a supervised native R2C jog")


def require_hold_opt_in() -> None:
    require_motion_opt_in()
    if os.environ.get(FULL_INPUT_ENV) != "1":
        raise RuntimeError(f"Set {FULL_INPUT_ENV}=1 for supervised native OEM directional input")


def require_estop_opt_in() -> None:
    require_motion_opt_in()
    if os.environ.get(ESTOP_ENV) != "1":
        raise RuntimeError(f"Set {ESTOP_ENV}=1 for a supervised OEM emergency stop at rest")


def validate_profile(path: Path, profile: str) -> dict:
    if profile not in SIM_PROFILES | {"native"} | NATIVE_MOTION_PROFILES:
        raise RuntimeError(f"Unknown loopback profile {profile}")
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    hardware = config.get("hardware", {})
    backend = hardware.get("config", {})
    expected_backend = "sim" if profile in SIM_PROFILES else "native"
    if hardware.get("type") != "genisom_l1" or backend.get("backend") != expected_backend:
        raise RuntimeError(f"Expected an explicit Genisom {expected_backend} profile in {path}")
    runtime = config.get("runtime", {})
    receive_only = profile == "native"
    if runtime.get("dry_run") is not receive_only or backend.get("allow_motion") is not (
        not receive_only
    ):
        raise RuntimeError(f"Unexpected dry_run or allow_motion settings for {profile}")
    if (
        expected_backend == "native"
        and runtime.get("keyboard_control", {}).get("enabled") is not False
    ):
        raise RuntimeError(f"Native loopback requires keyboard control disabled for {profile}")
    if profile in NATIVE_MOTION_PROFILES:
        require_motion_opt_in()
    if profile in FULL_INPUT_PROFILES & NATIVE_MOTION_PROFILES:
        require_hold_opt_in()
    if profile == ESTOP_PROFILE:
        require_estop_opt_in()
    if profile in FULL_INPUT_PROFILES or profile in NATIVE_MOTION_PROFILES:
        if backend.get("allow_special") is not False or backend.get("allow_full_input") is not (
            profile in FULL_INPUT_PROFILES
        ):
            raise RuntimeError(f"Unexpected special-action or OEM-input settings for {profile}")
    return config


@contextmanager
def edge_profile(profile: str) -> Iterator[Path]:
    if profile in NATIVE_MOTION_PROFILES or profile in FULL_INPUT_PROFILES:
        if profile in SIM_PROFILES:
            config = validate_profile(SIM_CONFIG, "sim")
        else:
            require_motion_opt_in()
            config = validate_profile(NATIVE_CONFIG, "native")
        if profile in FULL_INPUT_PROFILES & NATIVE_MOTION_PROFILES:
            require_hold_opt_in()
        if profile == ESTOP_PROFILE:
            require_estop_opt_in()
        config["hardware"]["config"].update(
            allow_motion=True,
            allow_special=False,
            allow_full_input=profile in FULL_INPUT_PROFILES,
        )
        config["runtime"]["dry_run"] = False
        if profile in KEYBOARD_PROFILES:
            # The SDK waits for an action before publishing again. While the operator
            # is idle, refresh observations without injecting a motion command.
            config["runtime"].update(
                publish_hz=50,
                action_response_timeout_initial_s=0.04,
                action_response_timeout_s=0.04,
                action_response_timeout_backoff=1.0,
            )
        if profile in FULL_INPUT_PROFILES:
            rules = config["r2c_to_device"]["mappings"]
            if not any(rule.get("target") == "deadline_monotonic_ns" for rule in rules):
                rules.append(
                    {
                        "target": "deadline_monotonic_ns",
                        "source": f"extensions.{NOT_AFTER_FIELD}",
                        "required": False,
                    }
                )
        with tempfile.TemporaryDirectory(prefix="genisom-r2c-jog-") as temp_dir:
            path = Path(temp_dir) / "genisom_l1_native_jog.yaml"
            path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
            yield path
    else:
        path = SIM_CONFIG if profile in SIM_PROFILES else NATIVE_CONFIG
        validate_profile(path, profile)
        yield path


@contextmanager
def restrict_zenoh_to_loopback() -> Iterator[None]:
    # The 0.2.8 SDK client config exposes endpoints but leaves Zenoh scouting
    # and the default peer listen address enabled. Isolate both test peers.
    build = ZenohTransport._build_zenoh_config

    def loopback_config(transport, config, endpoints):
        if not endpoints or any(not value.startswith(f"tcp/{LOOPBACK}:") for value in endpoints):
            raise RuntimeError("Loopback test requires explicit TCP loopback endpoints")
        zenoh_config = build(transport, config, endpoints)
        zenoh_config.insert_json5("scouting/multicast/enabled", "false")
        zenoh_config.insert_json5("scouting/gossip/enabled", "false")
        if config.endpoint_role == "connect":
            zenoh_config.insert_json5("listen/endpoints", "[]")
        return zenoh_config

    with patch.object(ZenohTransport, "_build_zenoh_config", loopback_config):
        yield


def allocate_endpoint() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((LOOPBACK, 0))
        return f"tcp/{LOOPBACK}:{listener.getsockname()[1]}"


def check_joint_positions(observation: Observations) -> None:
    joints = observation.joint_states
    if len(joints.names) != 12 or len(set(joints.names)) != 12 or not all(joints.names):
        raise RuntimeError(f"Expected 12 named joints, got {joints.names!r}")
    if len(joints.position) != 12 or not all(math.isfinite(value) for value in joints.position):
        raise RuntimeError(f"Expected 12 finite joint positions, got {joints.position!r}")


def read_status(observation: Observations, backend: str) -> dict:
    extension = observation.extensions.get(STATUS_FIELD)
    if extension is None or extension.dtype != "STRING":
        raise RuntimeError(f"Observation is missing the STRING extension {STATUS_FIELD}")
    status = json.loads(extension.to_string())
    if not isinstance(status, dict) or not isinstance(status.get("armed"), bool):
        raise RuntimeError(f"Invalid armed state in {STATUS_FIELD}")
    if status.get("backend") != backend:
        raise RuntimeError(f"Expected {backend} telemetry in {STATUS_FIELD}")
    return status


def check_vector(value, size: int, field: str) -> tuple[float, ...]:
    if (
        not isinstance(value, list)
        or len(value) != size
        or not all(isinstance(item, (int, float)) and math.isfinite(item) for item in value)
    ):
        raise RuntimeError(f"Expected {size} finite numbers in {field}")
    return tuple(value)


@dataclass(frozen=True)
class SimState:
    observation: Observations
    armed: bool
    velocity: tuple[float, float, float]

    @property
    def observation_id(self) -> int:
        return self.observation.id

    @classmethod
    def from_observation(cls, observation: Observations) -> SimState:
        check_joint_positions(observation)
        status = read_status(observation, "sim")
        velocity = check_vector(status.get("body_velocity"), 3, "body_velocity")
        return cls(observation, status["armed"], velocity)

    def matches_velocity(self, expected: tuple[float, ...]) -> bool:
        return all(
            math.isclose(actual, target, rel_tol=1e-4, abs_tol=1e-5)
            for actual, target in zip(self.velocity, expected, strict=True)
        )


def next_observation(
    inbox: Queue[Observations | None], deadline: float, after_id: int = 0
) -> Observations:
    while True:
        time_left = deadline - time.monotonic()
        if time_left <= 0:
            raise TimeoutError(f"Timed out waiting for a new observation after ID {after_id}")
        try:
            observation = inbox.get(timeout=time_left)
        except Empty:
            raise TimeoutError(
                f"Timed out waiting for a new observation after ID {after_id}"
            ) from None
        if observation is None:
            raise RuntimeError("Edge client exited before loopback completed")
        if observation.id > after_id:
            return observation


def next_state(inbox: Queue[Observations | None], deadline: float, after_id: int = 0) -> SimState:
    return SimState.from_observation(next_observation(inbox, deadline, after_id))


def observe_native_telemetry(inbox: Queue[Observations | None], deadline: float) -> None:
    last_id = 0
    for sample in (1, 2):
        while True:
            observation = next_observation(inbox, deadline, last_id)
            last_id = observation.id
            status = read_status(observation, "native")
            if status["armed"] or status.get("allow_motion") is not False:
                raise RuntimeError("Native telemetry unexpectedly reported armed or motion enabled")
            if status.get("connected") is True:
                break
        check_joint_positions(observation)
        optional_pose = {
            field: check_vector(status[field], size, field)
            for field, size in (("position", 3), ("quaternion_xyzw", 4), ("rpy", 3))
            if status.get(field) is not None
        }
        print(
            f"PASS native sample {sample} id={last_id} connected=true armed=false allow_motion=false "
            f"joints=12 pose={json.dumps(optional_pose, separators=(',', ':'))}",
            flush=True,
        )


def publish_action(
    session: R2CSession, observation_id: int, field: str, payload: ExtensionValue
) -> None:
    session.publish_actions(
        Actions(
            timestamp=int(time.time() * 1000),
            id=observation_id,
            chunk_size=1,
            extensions={field: payload},
        )
    )


def expect_action(
    publish: SimActionPublisher,
    inbox: Queue[Observations | None],
    current: SimState,
    deadline: float,
    field: str,
    payload: ExtensionValue,
    predicate: Callable[[SimState], bool],
    label: str,
) -> SimState:
    step_deadline = min(deadline, time.monotonic() + 4.0)
    try:
        while True:
            publish(current.observation, field, payload)
            current = next_state(inbox, step_deadline, current.observation_id)
            if predicate(current):
                print(f"PASS {label}", flush=True)
                return current
    except TimeoutError as error:
        raise TimeoutError(f"{label}: last state {current}") from error


def exercise_simulator(
    publish: SimActionPublisher, inbox: Queue[Observations | None], deadline: float
) -> None:
    current = next_state(inbox, deadline)
    if current.armed or not current.matches_velocity(ZERO):
        raise RuntimeError(f"Simulation must start disarmed and stationary, got {current}")
    print("PASS observation schema and stationary disarmed startup", flush=True)

    current = expect_action(
        publish,
        inbox,
        current,
        deadline,
        PRIMITIVE_FIELD,
        ExtensionValue.from_string("arm"),
        lambda state: state.armed and state.matches_velocity(ZERO),
        "arm",
    )
    twist = ExtensionValue.from_ndarray(np.asarray(TEST_TWIST, dtype=np.float32))

    def moving(state: SimState) -> bool:
        return state.armed and state.matches_velocity(TEST_TWIST[:3])

    current = expect_action(publish, inbox, current, deadline, TWIST_FIELD, twist, moving, "twist")

    # No publication after the observed nonzero command. Only the simulator's
    # elapsed-time stop can produce the armed, stationary observation here.
    expiry_deadline = min(deadline, time.monotonic() + 3.0)
    while True:
        current = next_state(inbox, expiry_deadline, current.observation_id)
        if not current.armed:
            raise RuntimeError("Watchdog expiry unexpectedly disarmed the simulator")
        if current.matches_velocity(ZERO):
            break
    print("PASS watchdog expiry zeroes motion without input or disarm", flush=True)

    current = expect_action(
        publish,
        inbox,
        current,
        deadline,
        TWIST_FIELD,
        twist,
        moving,
        "twist after expiry",
    )
    current = expect_action(
        publish,
        inbox,
        current,
        deadline,
        PRIMITIVE_FIELD,
        ExtensionValue.from_string("stop"),
        lambda state: not state.armed and state.matches_velocity(ZERO),
        "stop and disarm",
    )
    publish(current.observation, TWIST_FIELD, twist)
    current = next_state(inbox, min(deadline, time.monotonic() + 3.0), current.observation_id)
    if current.armed or not current.matches_velocity(ZERO):
        raise RuntimeError(f"Disarmed simulator accepted motion after stop: {current}")


def exercise_cloud_model(
    session: R2CSession,
    inbox: Queue[Observations | None],
    deadline: float,
) -> None:
    try:
        from cloudrobo_r2c.inference.r2c_cloud_adapter import R2CCloudAdapter, R2CCloudAdapterConfig
    except ImportError as error:
        raise RuntimeError(
            "Install the SDK's optional model dependencies before running --sim-cloud-model"
        ) from error

    policy = Mock(spec=["infer"])
    config = R2CCloudAdapterConfig(cloud_config_path=str(CLOUD_MAPPING))
    with closing(R2CCloudAdapter(session=session, config=config, policy_client=policy)) as cloud:

        def publish(observation: Observations, field: str, payload: ExtensionValue) -> None:
            if field == PRIMITIVE_FIELD:
                policy.infer.return_value = {"primitive": payload.to_string()}
            elif field == TWIST_FIELD:
                policy.infer.return_value = {"twist": payload.to_ndarray().tolist()}
            else:
                raise RuntimeError(f"Unsupported simulator action field {field!r}")
            cloud.on_observations_routed(observation)
            if policy.infer.call_args.args[0] != {
                "joint_position": observation.joint_states.position
            }:
                raise RuntimeError(
                    "SDK model input did not preserve the current observation's joint positions"
                )

        exercise_simulator(publish, inbox, deadline)


def jog_status(observation: Observations, allowed_modes: set[int] | None = None) -> dict:
    status = read_status(observation, "native")
    if status.get("connected") is not True or status.get("allow_motion") is not True:
        raise RuntimeError("Native jog requires connected and motion-enabled feedback")
    mode = status.get("control_mode")
    if allowed_modes is not None and (not isinstance(mode, int) or isinstance(mode, bool) or mode not in allowed_modes):
        label = "INIT (7)" if mode == 7 else repr(mode)
        raise RuntimeError(
            f"Control mode {label} does not permit a native jog; use the OEM controls first"
        )
    check_joint_positions(observation)
    return status


def publish_paired(
    session: R2CSession,
    observation: Observations,
    field: str,
    payload: ExtensionValue,
) -> None:
    require_fresh_observation(observation, max_age_ms=750)
    publish_action(session, observation.id, field, payload)


def require_fresh_observation(observation: Observations, *, max_age_ms: int) -> None:
    age_ms = time.time_ns() // 1_000_000 - observation.timestamp
    if not 0 <= age_ms <= max_age_ms:
        raise RuntimeError(f"Observation ID {observation.id} is stale ({age_ms} ms)")


def stationary_standing(status: dict) -> bool:
    if status["control_mode"] not in STANDING_MODES:
        return False
    return stationary(status)


def stationary(status: dict) -> bool:
    velocity = check_vector(status.get("body_velocity"), 3, "body_velocity")
    return math.hypot(*velocity) <= 0.05


def ensure_stationary_standing(
    session: R2CSession,
    inbox: Queue[Observations | None],
    current: Observations,
    status: dict,
    deadline: float,
) -> Observations:
    if status["control_mode"] not in STANDING_MODES:
        if not stationary(status):
            raise RuntimeError("Stand-up request requires low incoming body velocity")
        publish_paired(session, current, PRIMITIVE_FIELD, ExtensionValue.from_string("stand_up"))
        print(f"STAND_UP_PUBLISHED observation={current.id}", flush=True)
    else:
        print(
            f"STAND_UP_SKIPPED observation={current.id} control_mode={status['control_mode']}",
            flush=True,
        )
        if stationary_standing(status):
            return current

    # This loop observes the transition. The posture command is sent once.
    stand_deadline = min(deadline, time.monotonic() + 14.0)
    while True:
        current = next_observation(inbox, stand_deadline, current.id)
        status = jog_status(current, STAND_JOG_MODES)
        if not status["armed"] or status.get("function_mode") != SDK_FUNCTION_MODE:
            raise RuntimeError("Lost armed SDK feedback while waiting for stationary standing")
        if stationary_standing(status):
            print(
                f"STAND_CONFIRMED observation={current.id} control_mode={status['control_mode']}",
                flush=True,
            )
            return current


def exercise_native_jog(
    session: R2CSession,
    inbox: Queue[Observations | None],
    deadline: float,
    *,
    stand_up_first: bool = False,
    direction: str = "forward",
) -> None:
    forward, lateral, yaw = JOG_AXES[direction]
    allowed_modes = STAND_JOG_MODES if stand_up_first else MOTION_MODES
    current = next_observation(inbox, deadline)
    initial_deadline = min(deadline, time.monotonic() + 4.0)
    while read_status(current, "native").get("control_mode") in (None, 0):
        current = next_observation(inbox, initial_deadline, current.id)
    status = jog_status(current, allowed_modes)
    if status["armed"] or status.get("arm_requested") is not False:
        raise RuntimeError("Expected disarmed native feedback before sending any action")
    if not stationary(status):
        raise RuntimeError(
            "Native jog preflight requires stationary body velocity before any action"
        )
    print(
        f"PREFLIGHT_OK observation={current.id} control_mode={status['control_mode']} armed=false",
        flush=True,
    )
    publish_paired(session, current, PRIMITIVE_FIELD, ExtensionValue.from_string("arm"))
    print(f"ARM_PUBLISHED observation={current.id}", flush=True)

    arm_deadline = min(deadline, time.monotonic() + 4.0)
    while True:
        current = next_observation(inbox, arm_deadline, current.id)
        status = jog_status(current, allowed_modes)
        if status["armed"] and status.get("function_mode") == SDK_FUNCTION_MODE:
            break
    print(f"ARM_CONFIRMED observation={current.id} function_mode={SDK_FUNCTION_MODE}", flush=True)
    if stand_up_first:
        current = ensure_stationary_standing(session, inbox, current, status, deadline)

    pulse = ExtensionValue.from_ndarray(
        np.asarray((forward, lateral, yaw, NATIVE_JOG_DURATION_S), dtype=np.float32)
    )
    publish_paired(session, current, TWIST_FIELD, pulse)
    print(
        f"PULSE_PUBLISHED observation={current.id} direction={direction} forward={forward} "
        f"lateral={lateral} yaw={yaw} duration_s={NATIVE_JOG_DURATION_S}",
        flush=True,
    )
    time.sleep(NATIVE_JOG_DURATION_S + 0.05)

    current = next_observation(inbox, min(deadline, time.monotonic() + 2.0), current.id)
    jog_status(current)
    publish_paired(session, current, PRIMITIVE_FIELD, ExtensionValue.from_string("stop"))
    print(f"STOP_PUBLISHED observation={current.id}", flush=True)

    current = next_observation(inbox, min(deadline, time.monotonic() + 2.0), current.id)
    status = jog_status(current)
    if status["armed"] or status.get("arm_requested") is not False:
        raise RuntimeError("Fresh feedback did not confirm disarm after stop")
    print(f"DISARM_CONFIRMED observation={current.id} armed=false", flush=True)


def handle_edge_termination(_signum, _frame) -> None:
    raise KeyboardInterrupt


def hold_status(observation: Observations, native: bool, *, require_ready: bool = True) -> dict:
    if native:
        status = jog_status(observation, MOTION_MODES if require_ready else None)
        if status.get("allow_full_input") is not True:
            raise RuntimeError("Native direction hold requires OEM remote-input feedback enabled")
        return status
    check_joint_positions(observation)
    status = read_status(observation, "sim")
    if status.get("connected") is not True or status.get("control_mode") not in MOTION_MODES:
        raise RuntimeError("Simulator is disconnected or in an invalid control mode")
    return status


def publish_hold_lease(
    session: R2CSession,
    observation: Observations,
    axes: tuple[float, float, float],
    cutoff_ns: int,
) -> bool:
    require_fresh_observation(observation, max_age_ms=250)
    remaining_s = (cutoff_ns - time.monotonic_ns()) / 1_000_000_000
    if remaining_s <= 0:
        return False
    lease_s = min(remaining_s, HOLD_LEASE_S)
    forward, lateral, yaw = axes
    fields = (forward, yaw, lateral, 0.0, *([0.0] * 14), lease_s)
    action = Actions(
        timestamp=time.time_ns() // 1_000_000,
        id=observation.id,
        chunk_size=1,
        extensions={
            REMOTE_FIELD: ExtensionValue.from_ndarray(np.asarray(fields, dtype=np.float64)),
            NOT_AFTER_FIELD: ExtensionValue.from_string(str(cutoff_ns)),
        },
    )
    if time.monotonic_ns() >= cutoff_ns:
        return False
    session.publish_actions(action)
    return True


def hold_axes(direction: str) -> tuple[float, float, float]:
    return tuple(
        math.copysign(HOLD_MAGNITUDE, axis) if axis else 0.0 for axis in JOG_AXES[direction]
    )


def exercise_direction_hold(
    session: R2CSession,
    inbox: Queue[Observations | None],
    deadline: float,
    direction: str,
    *,
    native: bool,
) -> None:
    axes = hold_axes(direction)
    current = next_observation(inbox, deadline)
    if native:
        warmup_deadline = min(deadline, time.monotonic() + 4.0)
        while read_status(current, "native").get("control_mode") in (None, 0):
            current = next_observation(inbox, warmup_deadline, current.id)
    status = hold_status(current, native)
    if (
        status["armed"]
        or (native and status.get("arm_requested") is not False)
        or not stationary(status)
    ):
        raise RuntimeError(
            "Direction hold requires stationary, disarmed feedback before any action"
        )
    print(
        f"PREFLIGHT_OK observation={current.id} control_mode={status['control_mode']} armed=false",
        flush=True,
    )

    leases = 0
    sim_motion_seen = False
    try:
        publish_paired(session, current, PRIMITIVE_FIELD, ExtensionValue.from_string("arm"))
        print(f"ARM_PUBLISHED observation={current.id}", flush=True)
        arm_deadline = min(deadline, time.monotonic() + 4.0)
        while True:
            current = next_observation(inbox, arm_deadline, current.id)
            status = hold_status(current, native)
            if status["armed"] and status.get("function_mode") == SDK_FUNCTION_MODE:
                break
        if not stationary(status):
            raise RuntimeError("Direction hold requires stationary feedback after SDK enable")
        if time.monotonic() + HOLD_DURATION_S + 1.0 >= deadline:
            raise TimeoutError("Direction hold deadline leaves insufficient time to observe disarm")
        print(
            f"ARM_CONFIRMED observation={current.id} function_mode={SDK_FUNCTION_MODE}", flush=True
        )

        cutoff_ns = time.monotonic_ns() + int(HOLD_DURATION_S * 1_000_000_000)
        cutoff_s = cutoff_ns / 1_000_000_000
        while time.monotonic_ns() < cutoff_ns:
            if not publish_hold_lease(session, current, axes, cutoff_ns):
                break
            leases += 1
            if leases == 1:
                forward, lateral, yaw = axes
                print(
                    f"HOLD_STARTED direction={direction} forward={forward} lateral={lateral} yaw={yaw} "
                    f"limit_s={HOLD_DURATION_S} lease_max_s={HOLD_LEASE_S}",
                    flush=True,
                )
            try:
                current = next_observation(
                    inbox, min(cutoff_s, time.monotonic() + HOLD_LEASE_S), current.id
                )
            except TimeoutError as error:
                if time.monotonic_ns() >= cutoff_ns:
                    break
                raise TimeoutError(
                    "Fresh direction-hold feedback lost; no further lease sent"
                ) from error
            status = hold_status(current, native)
            if not status["armed"] or status.get("function_mode") != SDK_FUNCTION_MODE:
                raise RuntimeError("Lost armed SDK feedback during direction hold")
            if not native:
                velocity = check_vector(status.get("body_velocity"), 3, "body_velocity")
                if velocity != ZERO:
                    if velocity != axes:
                        raise RuntimeError(
                            f"Simulator reported unexpected direction: {velocity} != {axes}"
                        )
                    sim_motion_seen = True
    finally:
        # The SDK's preemptive ID clears any queued action and does not depend on
        # obtaining another observation. Only the zero/disarm request uses it.
        publish_action(session, -1, PRIMITIVE_FIELD, ExtensionValue.from_string("stop"))
        print("STOP_PUBLISHED preemptive=true", flush=True)

    stop_deadline = min(deadline, time.monotonic() + 2.0)
    while True:
        current = next_observation(inbox, stop_deadline, current.id)
        status = hold_status(current, native, require_ready=False)
        if not status["armed"] and (not native or status.get("arm_requested") is False):
            break
    if not native and (not sim_motion_seen or not stationary(status)):
        raise RuntimeError("Simulator motion direction or stationary stop was unconfirmed")
    print(f"DISARM_CONFIRMED observation={current.id} armed=false", flush=True)
    print(
        f"DIRECTION_HOLD_COMPLETED direction={direction} leases={leases} native={str(native).lower()}",
        flush=True,
    )


def wait_for_posture(
    inbox: Queue[Observations | None],
    current: Observations,
    deadline: float,
    expected: set[int],
    label: str,
    *,
    allow_move_confirmation: bool = False,
) -> tuple[Observations, bool]:
    last_mode = None
    move_ids: list[int] = []
    last_move_timestamp = 0
    while True:
        try:
            current = next_observation(inbox, deadline, current.id)
        except TimeoutError as error:
            raise TimeoutError(
                f"No stationary {label} feedback; last control_mode={last_mode}"
            ) from error
        status = jog_status(current, MOTION_MODES | {SEATED_MODE})
        last_mode = status["control_mode"]
        if not status["armed"] or status.get("function_mode") != SDK_FUNCTION_MODE:
            raise RuntimeError(f"Lost armed SDK feedback while waiting for {label}")
        if last_mode in expected and stationary(status):
            print(
                f"{label}_CONFIRMED observation={current.id} control_mode={last_mode}", flush=True
            )
            return current, False
        if (
            allow_move_confirmation
            and last_mode == MOVE_MODE
            and stationary(status)
            and status.get("motion_active") is False
            and current.timestamp > last_move_timestamp
        ):
            move_ids.append(current.id)
            last_move_timestamp = current.timestamp
            if len(move_ids) == MOVE_SAMPLES_FOR_CONFIRMATION:
                observations = ",".join(str(observation_id) for observation_id in move_ids)
                print(
                    f"STATIONARY_MOVE_MODE control_mode={MOVE_MODE} observations={observations}",
                    flush=True,
                )
                return current, True
        else:
            move_ids.clear()


def exercise_native_posture_cycle(
    session: R2CSession,
    inbox: Queue[Observations | None],
    deadline: float,
    *,
    allow_move_confirmation: bool = False,
) -> bool:
    current = next_observation(inbox, deadline)
    warmup_deadline = min(deadline, time.monotonic() + 4.0)
    while read_status(current, "native").get("control_mode") in (None, 0):
        current = next_observation(inbox, warmup_deadline, current.id)
    status = jog_status(current, MOTION_MODES)
    if status["armed"] or status.get("arm_requested") is not False or not stationary(status):
        raise RuntimeError(
            "Posture cycle requires stationary, disarmed native feedback before any action"
        )
    print(
        f"PREFLIGHT_OK observation={current.id} control_mode={status['control_mode']} armed=false",
        flush=True,
    )

    publish_paired(session, current, PRIMITIVE_FIELD, ExtensionValue.from_string("arm"))
    print(f"ARM_PUBLISHED observation={current.id}", flush=True)
    arm_deadline = min(deadline, time.monotonic() + 4.0)
    while True:
        current = next_observation(inbox, arm_deadline, current.id)
        status = jog_status(current, MOTION_MODES)
        if status["armed"] and status.get("function_mode") == SDK_FUNCTION_MODE:
            break
    if not stationary(status):
        raise RuntimeError("Posture cycle requires stationary SDK feedback before sit-down")
    print(f"ARM_CONFIRMED observation={current.id} function_mode={SDK_FUNCTION_MODE}", flush=True)

    publish_paired(session, current, PRIMITIVE_FIELD, ExtensionValue.from_string("sit_down"))
    print(f"SIT_DOWN_PUBLISHED observation={current.id}", flush=True)
    current, _ = wait_for_posture(inbox, current, deadline, {SEATED_MODE}, "SIT_DOWN")

    publish_paired(session, current, PRIMITIVE_FIELD, ExtensionValue.from_string("stand_up"))
    print(f"STAND_UP_PUBLISHED observation={current.id}", flush=True)
    current, needs_confirmation = wait_for_posture(
        inbox,
        current,
        deadline,
        STANDING_MODES,
        "STAND",
        allow_move_confirmation=allow_move_confirmation,
    )

    publish_paired(session, current, PRIMITIVE_FIELD, ExtensionValue.from_string("stop"))
    print(f"STOP_PUBLISHED observation={current.id}", flush=True)
    current = next_observation(inbox, min(deadline, time.monotonic() + 2.0), current.id)
    status = jog_status(current)
    if status["armed"] or status.get("arm_requested") is not False:
        raise RuntimeError("Fresh feedback did not confirm disarm after posture cycle")
    print(f"DISARM_CONFIRMED observation={current.id} armed=false", flush=True)
    if needs_confirmation and (
        status.get("control_mode") not in MOTION_MODES
        or status.get("motion_active") is not False
        or not stationary(status)
    ):
        raise RuntimeError("R2C_POSTURE_CYCLE_UNRESOLVED: post-stop feedback is not stationary")
    return needs_confirmation


def confirm_standing_in_terminal() -> None:
    print(
        "R2C_POSTURE_CYCLE_AWAITING_OPERATOR: MOVE_MODE persisted after stand; commands have ended",
        flush=True,
    )
    print(
        "Visually verify the L1 is standing. Type STANDING within 30 seconds: ", end="", flush=True
    )
    try:
        readable, _, _ = select.select([sys.stdin], [], [], OPERATOR_CONFIRMATION_TIMEOUT_S)
        response = sys.stdin.readline() if readable else ""
    except (KeyboardInterrupt, EOFError, OSError) as error:
        raise RuntimeError(
            "R2C_POSTURE_CYCLE_UNRESOLVED: no terminal standing confirmation"
        ) from error
    if response.strip() != "STANDING":
        raise RuntimeError("R2C_POSTURE_CYCLE_UNRESOLVED: no terminal standing confirmation")
    print(
        "R2C_POSTURE_CYCLE_COMPLETED: SDK confirmed sit and disarm; operator confirmed standing",
        flush=True,
    )


def shutdown_observation(
    inbox: Queue[Observations | None],
    deadline: float,
    label: str,
    after_id: int = 0,
) -> Observations:
    try:
        observation = next_observation(inbox, deadline, after_id)
    except TimeoutError as error:
        raise TimeoutError(f"{label}: no advancing native feedback") from error
    require_fresh_observation(observation, max_age_ms=750)
    return observation


def shutdown_stationary(status: dict) -> bool:
    return status.get("motion_active") is False and stationary(status)


def wait_for_seated_at_rest(
    inbox: Queue[Observations | None],
    current: Observations,
    deadline: float,
    *,
    armed: bool,
) -> Observations:
    ids: list[int] = []
    last_timestamp = current.timestamp
    label = "WAITING_FOR_SIT_DOWN" if armed else "PREFLIGHT_ESTOP_NO_ACTION"
    allowed_modes = MOTION_MODES | {SEATED_MODE} if armed else {SEATED_MODE}
    while len(ids) < STABLE_SEATED_SAMPLES:
        current = shutdown_observation(inbox, deadline, label, current.id)
        status = jog_status(current, allowed_modes)
        if status["armed"] is not armed or status.get("arm_requested") is not armed:
            raise RuntimeError(f"{label}: unexpected SDK arm state")
        if armed and status.get("function_mode") != SDK_FUNCTION_MODE:
            raise RuntimeError(f"{label}: lost SDK mode")
        if (
            status["control_mode"] == SEATED_MODE
            and shutdown_stationary(status)
            and current.timestamp > last_timestamp
        ):
            ids.append(current.id)
        else:
            ids.clear()
        last_timestamp = current.timestamp
    print(
        f"SIT_DOWN_STABLE observations={','.join(map(str, ids))} armed={str(armed).lower()}",
        flush=True,
    )
    return current


def exercise_native_shutdown(
    session: R2CSession,
    inbox: Queue[Observations | None],
    deadline: float,
    *,
    estop: bool,
) -> None:
    label = "PREFLIGHT_ESTOP_NO_ACTION" if estop else "PREFLIGHT_LOWER_NO_ACTION"
    current = shutdown_observation(inbox, deadline, label)
    warmup_deadline = min(deadline, time.monotonic() + 4.0)
    while read_status(current, "native").get("control_mode") in (None, 0):
        current = shutdown_observation(inbox, warmup_deadline, label, current.id)
    expected_modes = {SEATED_MODE} if estop else MOTION_MODES
    status = jog_status(current, expected_modes)
    if (
        status["armed"]
        or status.get("arm_requested") is not False
        or not shutdown_stationary(status)
    ):
        raise RuntimeError(f"{label}: requires stationary, disarmed native feedback")
    if estop:
        current = wait_for_seated_at_rest(inbox, current, deadline, armed=False)
    print(f"SHUTDOWN_PREFLIGHT_OK observation={current.id} armed=false", flush=True)

    publish_paired(session, current, PRIMITIVE_FIELD, ExtensionValue.from_string("arm"))
    print(f"ARM_PUBLISHED observation={current.id}", flush=True)
    arm_deadline = min(deadline, time.monotonic() + 4.0)
    while True:
        current = shutdown_observation(inbox, arm_deadline, "SDK_ARM_NOT_CONFIRMED", current.id)
        status = jog_status(current, expected_modes)
        if not shutdown_stationary(status):
            raise RuntimeError("SDK_ARM_NOT_CONFIRMED: robot is no longer stationary")
        if (
            status["armed"]
            and status.get("arm_requested") is True
            and status.get("function_mode") == SDK_FUNCTION_MODE
        ):
            break
    print(f"ARM_CONFIRMED observation={current.id} function_mode={SDK_FUNCTION_MODE}", flush=True)

    if estop:
        publish_paired(
            session, current, PRIMITIVE_FIELD, ExtensionValue.from_string("emergency_stop")
        )
        print(f"OEM_ESTOP_PUBLISHED observation={current.id}", flush=True)
        while True:
            current = shutdown_observation(
                inbox, deadline, "OEM_ESTOP_PUBLISHED_FEEDBACK_UNCONFIRMED", current.id
            )
            status = jog_status(current, {SEATED_MODE, ESTOP_MODE})
            if (
                status["control_mode"] == ESTOP_MODE
                and not status["armed"]
                and status.get("arm_requested") is False
            ):
                print(
                    f"OEM_ESTOP_CONFIRMED observation={current.id} control_mode={ESTOP_MODE} armed=false",
                    flush=True,
                )
                return

    publish_paired(session, current, PRIMITIVE_FIELD, ExtensionValue.from_string("sit_down"))
    print(f"SIT_DOWN_PUBLISHED observation={current.id}", flush=True)
    current = wait_for_seated_at_rest(inbox, current, deadline, armed=True)
    publish_paired(session, current, PRIMITIVE_FIELD, ExtensionValue.from_string("stop"))
    print(f"STOP_PUBLISHED observation={current.id}", flush=True)
    current = shutdown_observation(
        inbox, min(deadline, time.monotonic() + 2.0), "LOWER_DISARM_UNCONFIRMED", current.id
    )
    status = jog_status(current, {SEATED_MODE})
    if (
        status["armed"]
        or status.get("arm_requested") is not False
        or not shutdown_stationary(status)
    ):
        raise RuntimeError(
            "LOWER_DISARM_UNCONFIRMED: expected stationary seated feedback and disarm"
        )
    print(
        f"LOWER_FOR_ESTOP_COMPLETED observation={current.id} control_mode={SEATED_MODE} armed=false",
        flush=True,
    )


def run_edge(endpoint: str, project_id: str, duration: str, profile: str, path_arg: str) -> None:
    path = Path(path_arg)
    validate_profile(path, profile)
    if profile == "native":
        os.environ[MOTION_ENV] = "0"
    elif profile in NATIVE_MOTION_PROFILES:
        signal.signal(signal.SIGTERM, handle_edge_termination)
    with restrict_zenoh_to_loopback():
        edge_main(
            [
                "--robot-config",
                str(path),
                "--client-config",
                "",
                "--project-id",
                project_id,
                "--device-id",
                f"genisom-{profile}",
                "--client-id",
                "edge",
                "--mode",
                "peer",
                "--endpoint-role",
                "connect",
                "--endpoints",
                endpoint,
                "--duration",
                duration,
            ]
        )


def stop_edge(process: subprocess.Popen, native_jog: bool) -> None:
    if process.poll() is None:
        process.send_signal(signal.SIGTERM if native_jog else signal.SIGINT)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def run_loopback(
    timeout: float,
    profile: str,
    path: Path,
    *,
    direction: str = "forward",
    allow_move_confirmation: bool = False,
    keyboard: Callable[[R2CSession, Queue[Observations | None], float], None] | None = None,
) -> bool:
    if (profile in KEYBOARD_PROFILES) != (keyboard is not None):
        raise ValueError("Keyboard profiles require a terminal callback")
    endpoint = allocate_endpoint()
    project_id = f"l1-loopback-{uuid4().hex}"
    inbox: Queue[Observations | None] = Queue()
    needs_confirmation = False
    config = ClientConfig(
        project_id=project_id,
        device_id=f"genisom-{profile}",
        client_id="test-peer",
        endpoints=[endpoint],
        endpoint_role="listen",
        mode="peer",
    )
    with restrict_zenoh_to_loopback(), closing(R2CClient.connect(config)) as session:
        publication_guard = (
            patch.object(
                session.transport,
                "publish",
                side_effect=RuntimeError("Native test peer is receive-only"),
            )
            if profile == "native"
            else nullcontext()
        )
        with publication_guard, tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as edge_log:
            session.subscribe_observations(inbox.put, decode_images=False)
            process = subprocess.Popen(
                [
                    os.path.realpath(sys.executable),
                    str(Path(__file__).resolve()),
                    "--edge",
                    endpoint,
                    project_id,
                    str(timeout + 5),
                    profile,
                    str(path),
                ],
                stdout=edge_log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                shell=False,
                close_fds=True,
            )

            def report_exit() -> None:
                process.wait()
                inbox.put(None)

            monitor = Thread(target=report_exit, daemon=True)
            monitor.start()
            try:
                deadline = time.monotonic() + timeout
                if keyboard is not None:
                    keyboard(session, inbox, deadline)
                elif profile == "native":
                    observe_native_telemetry(inbox, deadline)
                elif profile in HOLD_PROFILES:
                    exercise_direction_hold(
                        session,
                        inbox,
                        deadline,
                        direction,
                        native=profile == "native-direction-hold",
                    )
                elif profile == "native-posture-cycle":
                    needs_confirmation = exercise_native_posture_cycle(
                        session,
                        inbox,
                        deadline,
                        allow_move_confirmation=allow_move_confirmation,
                    )
                elif profile in SHUTDOWN_PROFILES:
                    exercise_native_shutdown(
                        session, inbox, deadline, estop=profile == ESTOP_PROFILE
                    )
                elif profile in NATIVE_MOTION_PROFILES:
                    exercise_native_jog(
                        session,
                        inbox,
                        deadline,
                        stand_up_first=profile == "native-stand-jog",
                        direction=direction,
                    )
                elif profile == CLOUD_SIM_PROFILE:
                    exercise_cloud_model(session, inbox, deadline)
                else:

                    def publish(
                        observation: Observations, field: str, payload: ExtensionValue
                    ) -> None:
                        publish_action(session, observation.id, field, payload)

                    exercise_simulator(publish, inbox, deadline)
            except Exception:
                edge_log.seek(0)
                log = edge_log.read()
                if profile in NATIVE_MOTION_PROFILES:
                    log = "\n".join(log.splitlines()[-8:])
                print("Edge client log:\n" + log[-12000:], file=sys.stderr)
                raise
            finally:
                stop_edge(process, native_jog=profile in NATIVE_MOTION_PROFILES)
                monitor.join(timeout=1)
            if profile in {"sim", CLOUD_SIM_PROFILE}:
                edge_log.seek(0)
                if "Genisom L1 is not armed in this session" not in edge_log.read():
                    raise RuntimeError(
                        "A stationary observation did not establish that the adapter rejected motion"
                    )
    if profile == "native":
        print("PASS R2C 0.2.8 native telemetry via loopback (receive-only test peer)", flush=True)
    elif profile in FULL_INPUT_PROFILES or profile in SHUTDOWN_PROFILES:
        return False
    elif profile == "native-posture-cycle":
        if not needs_confirmation:
            print(
                "R2C_POSTURE_CYCLE_COMPLETED: SDK feedback confirmed sit, stand, and disarm",
                flush=True,
            )
    elif profile in NATIVE_MOTION_PROFILES:
        print(
            "R2C_JOG_SEQUENCE_COMPLETED: pulse published; physical motion requires observation",
            flush=True,
        )
    else:
        print("PASS disarmed simulator rejects motion after stop", flush=True)
        label = (
            "cloud model via loopback to the simulated L1"
            if profile == CLOUD_SIM_PROFILE
            else "loopback integration"
        )
        print(f"PASS R2C 0.2.8 {label}", flush=True)
    return needs_confirmation


def main() -> None:
    if len(sys.argv) == 7 and sys.argv[1] == "--edge":
        run_edge(*sys.argv[2:])
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--timeout-s",
        type=float,
        default=20.0,
        help="Overall test deadline in seconds (default 20)",
    )
    native = parser.add_mutually_exclusive_group()
    native.add_argument(
        "--native-telemetry",
        dest="profile",
        action="store_const",
        const="native",
        help="Receive two read-only observations from the native L1 profile",
    )
    native.add_argument(
        "--native-jog",
        dest="profile",
        action="store_const",
        const="native-jog",
        help="Publish one supervised native R2C pulse, then stop",
    )
    native.add_argument(
        "--native-stand-jog",
        dest="profile",
        action="store_const",
        const="native-stand-jog",
        help="Stand once if seated, wait for stationary standing, then publish one pulse and stop",
    )
    native.add_argument(
        "--native-posture-cycle",
        dest="profile",
        action="store_const",
        const="native-posture-cycle",
        help="Run one sit and stand cycle with confirmed posture feedback",
    )
    native.add_argument(
        "--native-lower-for-estop",
        dest="profile",
        action="store_const",
        const=LOWER_PROFILE,
        help="Sit once, then confirm stationary seated feedback and disarm",
    )
    native.add_argument(
        "--native-estop-at-rest",
        dest="profile",
        action="store_const",
        const=ESTOP_PROFILE,
        help="Issue one OEM emergency stop only after stable seated feedback",
    )
    native.add_argument(
        "--native-direction-hold",
        dest="profile",
        action="store_const",
        const="native-direction-hold",
        help="One supervised direction at 0.5 for at most 1 s using bounded OEM input",
    )
    native.add_argument(
        "--sim-direction-hold",
        dest="profile",
        action="store_const",
        const="sim-direction-hold",
        help="Verify one bounded direction through actual R2C loopback and simulated L1",
    )
    native.add_argument(
        "--sim-cloud-model",
        dest="profile",
        action="store_const",
        const=CLOUD_SIM_PROFILE,
        help="Verify SDK cloud model mapping and the simulated L1 over local R2C/Zenoh",
    )
    parser.add_argument(
        "--direction",
        choices=JOG_AXES,
        help="Direction for --native-jog (default forward) or a direction hold (required)",
    )
    parser.add_argument(
        "--confirm-standing-in-terminal",
        action="store_true",
        help="Allow operator confirmation when a posture cycle returns to stationary MOVE_MODE",
    )
    parser.set_defaults(profile="sim")
    args = parser.parse_args()
    if not math.isfinite(args.timeout_s) or args.timeout_s <= 0:
        parser.error("--timeout-s must be a positive finite number")
    if args.profile in HOLD_PROFILES and args.direction is None:
        parser.error("direction holds require --direction")
    if args.direction is not None and args.profile not in HOLD_PROFILES | {"native-jog"}:
        parser.error("--direction requires --native-jog or a direction hold")
    if args.confirm_standing_in_terminal:
        if args.profile != "native-posture-cycle":
            parser.error("--confirm-standing-in-terminal requires --native-posture-cycle")
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            parser.error("--confirm-standing-in-terminal requires an interactive terminal")
    try:
        with edge_profile(args.profile) as path:
            needs_confirmation = run_loopback(
                args.timeout_s,
                args.profile,
                path,
                direction=args.direction or "forward",
                allow_move_confirmation=args.confirm_standing_in_terminal,
            )
        if needs_confirmation:
            confirm_standing_in_terminal()
    except KeyboardInterrupt:
        parser.exit(130, "R2C loopback interrupted; edge shutdown requested\n")
    except (RuntimeError, OSError, ValueError) as error:  # TimeoutError ⊆ OSError
        parser.exit(1, f"R2C loopback aborted: {error}\n")


if __name__ == "__main__":
    main()
