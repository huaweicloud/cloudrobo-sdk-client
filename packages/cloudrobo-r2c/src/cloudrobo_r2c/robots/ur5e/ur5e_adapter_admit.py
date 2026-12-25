"""UR5e adapter with local force/admittance control for R2C minimal-infer.

The inference transport is always the R2C/Zenoh session created by
``cloudroboclient.build_session``.  This adapter only owns local sensor
acquisition and force-aware RTDE execution; it does not establish an
inference WebSocket connection.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Mapping, Optional

import numpy as np
from scipy.linalg import inv
from scipy.spatial.transform import Rotation

from cloudrobo_r2c.robots.ur5e.ur5e_adapter_base_admit import (
    UR5eHardwareAdapter as _StandardUR5eHardwareAdapter,
)
from cloudrobo_r2c.robots.ur5e.kunwei_controller import KunweiController

logger = logging.getLogger(__name__)


class _EpisodeSafetyLimit(RuntimeError):
    """A measured force or TCP position exceeded an episode limit."""

    is_episode_safety_limit = True


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _finite_positive(value: Any, name: str, default: float) -> float:
    result = float(default if value is None else value)
    if not np.isfinite(result) or result <= 0:
        raise ValueError(f"ddpg.{name} must be a positive finite number")
    return result


@dataclass
class _MinimalDDPGRunner:
    """Local sensor/admittance controller for R2C minimal-infer.

    The adapter owns the hardware. R2C supplies policy actions.
    """

    adapter: "UR5eHardwareAdapter"
    config: Mapping[str, Any]

    _stop_event: threading.Event = field(default_factory=threading.Event, init=False)
    _started: threading.Event = field(default_factory=threading.Event, init=False)
    _force_seq: Deque[np.ndarray] = field(default_factory=deque, init=False)
    _episodes: int = field(default=0, init=False)
    _episode_origin: Optional[np.ndarray] = field(default=None, init=False, repr=False)
    _force_sensor: Any = field(default=None, init=False, repr=False)
    _force_thread: Optional[threading.Thread] = field(default=None, init=False, repr=False)
    _force_stop: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _force_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _force_latest: Optional[np.ndarray] = field(default=None, init=False, repr=False)
    _force_timestamp: float = field(default=float("-inf"), init=False, repr=False)
    _force_error: Optional[BaseException] = field(default=None, init=False, repr=False)
    _last_image_timestamp: float = field(default=float("-inf"), init=False, repr=False)
    _image_not_before: float = field(default=0.0, init=False, repr=False)
    _admittance_v: Optional[np.ndarray] = field(default=None, init=False, repr=False)
    _admittance_p: Optional[np.ndarray] = field(default=None, init=False, repr=False)
    _deployment_count: int = field(default=0, init=False)
    _episode_reset_pending: bool = field(default=False, init=False)
    _deployment_complete: threading.Event = field(
        default_factory=threading.Event, init=False, repr=False
    )

    def __post_init__(self) -> None:
        self.request_timeout = _finite_positive(
            self.config.get("request_timeout", 120.0), "request_timeout", 120.0
        )
        self.observation_timeout = _finite_positive(
            self.config.get("observation_timeout", 2.0),
            "observation_timeout", 2.0,
        )
        self.action_period = _finite_positive(
            self.config.get("action_period", 0.108), "action_period", 0.108
        )
        self.velocity_scale = _finite_positive(
            self.config.get("velocity_scale", 0.002), "velocity_scale", 0.002
        )
        self.insertion_velocity = _finite_positive(
            self.config.get("insertion_velocity", 0.001), "insertion_velocity", 0.001
        )
        self.force_threshold = _finite_positive(
            self.config.get(
                "force_threshold",
                self.config.get("force_threshold_move", 50.0),
            ),
            "force_threshold",
            50.0,
        )
        self.force_threshold_insert = _finite_positive(
            self.config.get("force_threshold_insert", 30.0),
            "force_threshold_insert", 30.0,
        )
        self.force_threshold_withdraw = _finite_positive(
            self.config.get("force_threshold_withdraw", 80.0),
            "force_threshold_withdraw", 80.0,
        )
        self.force_source = str(self.config.get("force_source", "kunwei")).lower()
        if self.force_source not in {"kunwei", "rtde"}:
            raise ValueError("ddpg.force_source must be 'kunwei' or 'rtde'")
        self.force_port = str(self.config.get(
            "force_port",
            "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_BG027ZLK-if00-port0",
        ))
        self.force_baudrate = int(self.config.get("force_baudrate", 460800))
        self.force_mode = str(self.config.get("force_mode", "poll"))
        self.force_unit = str(self.config.get("force_unit", "kgf"))
        self.force_timeout = _finite_positive(
            self.config.get("force_timeout", 0.1), "force_timeout", 0.1
        )
        self.force_startup_timeout = _finite_positive(
            self.config.get("force_startup_timeout", 30.0),
            "force_startup_timeout",
            30.0,
        )
        self.force_zero_samples = int(self.config.get("force_zero_samples", 200))
        if self.force_zero_samples < 1:
            raise ValueError("ddpg.force_zero_samples must be positive")
        self.force_xy_sign = float(self.config.get("force_xy_sign", -1.0))
        if not np.isfinite(self.force_xy_sign) or self.force_xy_sign == 0:
            raise ValueError("ddpg.force_xy_sign must be finite and non-zero")
        self.admittance_dt = _finite_positive(
            self.config.get("admittance_dt", 0.0054), "admittance_dt", 0.0054
        )
        self.admittance_d = np.asarray(
            self.config.get("admittance_d", [2000, 2000, 1200, 0, 4900, 0]),
            dtype=np.float64,
        )
        self.admittance_m = np.asarray(
            self.config.get("admittance_m", [110, 110, 110, 1600, 1600, 1600]),
            dtype=np.float64,
        )
        if self.admittance_d.shape != (6,) or self.admittance_m.shape != (6,):
            raise ValueError("ddpg.admittance_d and admittance_m must have six values")
        self.insert_admittance_d = np.asarray(
            self.config.get("insert_admittance_d", [3000, 3000, 2000, 0, 4900, 0]),
            dtype=np.float64,
        )
        if self.insert_admittance_d.shape != (6,):
            raise ValueError("ddpg.insert_admittance_d must have six values")
        self.jud_insert = float(self.config.get("jud_insert", 0.018))
        self.insert_depth = float(self.config.get("insert_depth", 0.034))
        self.hole_range_threshold = _finite_positive(
            self.config.get("hole_range_threshold", 0.02),
            "hole_range_threshold",
            0.02,
        )
        self.wrong_direction_threshold = float(
            self.config.get("wrong_direction_threshold", -0.005)
        )
        if not np.isfinite(self.wrong_direction_threshold) or self.wrong_direction_threshold > 0:
            raise ValueError("ddpg.wrong_direction_threshold must be finite and non-positive")
        self.min_insertion_velocity = _finite_positive(
            self.config.get("min_insertion_velocity", 0.0002),
            "min_insertion_velocity", 0.0002,
        )
        self.insertion_xy_velocity_limit = _finite_positive(
            self.config.get("insertion_xy_velocity_limit", 0.0002),
            "insertion_xy_velocity_limit", 0.0002,
        )
        self.insertion_force_slowdown = float(
            self.config.get("insertion_force_slowdown", 10.0)
        )
        self.plug_out_velocity = -_finite_positive(
            abs(float(self.config.get("plug_out_velocity", -0.002))),
            "plug_out_velocity", 0.002,
        )
        self.max_moves_per_step = int(
            self.config.get(
                "max_moves_per_step",
                self.config.get("max_moves_per_steps", 20),
            )
        )
        self.max_moves_in_insert = int(self.config.get("max_moves_in_insert", 15000))
        if self.max_moves_per_step < 1 or self.max_moves_in_insert < 1:
            raise ValueError("ddpg low-level move limits must be positive")
        self.reset_to_origin = _as_bool(self.config.get("reset_to_origin"), True)
        self.reset_xy_range = float(self.config.get("reset_xy_range", 0.003))
        if not np.isfinite(self.reset_xy_range) or self.reset_xy_range < 0:
            raise ValueError("ddpg.reset_xy_range must be finite and non-negative")
        origin_default = [
            0.1325967213653227, -0.4570452038762245, 0.2839844709845537,
            0.12365403485500122, -3.125669076914175, 0.030566120135317124,
        ]
        origin = np.asarray(self.config.get("rt_origin_rtde", origin_default), dtype=np.float64)
        if origin.shape != (6,) or not np.all(np.isfinite(origin)):
            raise ValueError("ddpg.rt_origin_rtde must be a finite six-value pose")
        self._episode_origin = origin
        self.safety_fence = _finite_positive(
            self.config.get("safety_fence", 0.045), "safety_fence", 0.045
        )
        self.max_steps = int(
            self.config.get(
                "max_steps",
                self.config.get("max_interacted_steps", 300),
            )
        )
        if self.max_steps <= 0:
            raise ValueError("ddpg.max_steps must be positive")
        self.max_deployments = int(
            self.config.get("max_deployments", self.max_steps)
        )
        if self.max_deployments <= 0:
            raise ValueError("ddpg.max_deployments must be positive")
        self.repeat_episodes = _as_bool(self.config.get("repeat_episodes"), False)
        self.return_to_origin_on_limit = _as_bool(
            self.config.get("return_to_origin_on_limit"), True
        )
        self.return_timeout_s = _finite_positive(
            self.config.get("return_timeout_s", 15.0),
            "return_timeout_s",
            15.0,
        )
        self.return_position_tolerance_m = _finite_positive(
            self.config.get("return_position_tolerance_m", 0.002),
            "return_position_tolerance_m",
            0.002,
        )
        self.return_rotation_tolerance_rad = _finite_positive(
            self.config.get("return_rotation_tolerance_rad", 0.03),
            "return_rotation_tolerance_rad",
            0.03,
        )
        self.max_episodes = self.config.get("max_episodes")
        if self.max_episodes is not None and int(self.max_episodes) <= 0:
            raise ValueError("ddpg.max_episodes must be positive")

        # Match the legacy ddpg_client startup sequence.  That client passed
        # ``--grip_switch_on_start True`` and closed the DH gripper before the
        # first episode/reset.  Keep it configurable for deployments where the
        # gripper should remain untouched during startup.
        self.grip_switch_on_start = _as_bool(
            self.config.get("grip_switch_on_start"), False
        )
        self.gripper_target_position = int(
            self.config.get("gripper_target_position", 0)
        )
        self.gripper_speed = int(self.config.get("gripper_speed", 30))
        self.gripper_force = int(self.config.get("gripper_force", 30))
        self.gripper_grip_timeout = _finite_positive(
            self.config.get("gripper_grip_timeout", 5.0),
            "gripper_grip_timeout",
            5.0,
        )
        self.gripper_settle_time = float(
            self.config.get("gripper_settle_time", 0.5)
        )
        self.gripper_require_object = _as_bool(
            self.config.get("gripper_require_object"), self.grip_switch_on_start
        )
        if not 0 <= self.gripper_target_position <= 1000:
            raise ValueError("ddpg.gripper_target_position must be in [0, 1000]")
        if not 1 <= self.gripper_speed <= 100:
            raise ValueError("ddpg.gripper_speed must be in [1, 100]")
        if not 1 <= self.gripper_force <= 100:
            raise ValueError("ddpg.gripper_force must be in [1, 100]")
        if not np.isfinite(self.gripper_settle_time) or self.gripper_settle_time < 0:
            raise ValueError("ddpg.gripper_settle_time must be non-negative and finite")

        self.image_camera = str(self.config.get("image_camera", "wrist"))
        self.image_top = int(self.config.get("image_top", 200))
        self.image_left = int(self.config.get("image_left", 480))
        self.image_height = int(self.config.get("image_height", 96))
        self.image_width = int(self.config.get("image_width", 128))
        self.ft_seq_len = int(self.config.get("ft_seq_len", 97))
        self.img_latent_dim = int(self.config.get("img_latent_dim", 64))
        self.use_image_mask = _as_bool(self.config.get("use_image_mask"), False)
        self.mask_img_path = str(self.config.get("mask_img_path", ""))
        self._mask: Optional[np.ndarray] = None
        if min(self.image_height, self.image_width, self.ft_seq_len, self.img_latent_dim) <= 0:
            raise ValueError("ddpg image and observation dimensions must be positive")
        self._force_seq = deque(maxlen=self.ft_seq_len)

    @property
    def deployment_complete(self) -> bool:
        """Whether action execution must stop after a limit or reset failure."""
        return self._deployment_complete.is_set()

    # ------------------------------------------------------------------
    # Force acquisition and Cartesian admittance
    # ------------------------------------------------------------------

    def _start_force_sensor(self) -> None:
        if self.force_source == "rtde":
            return
        try:
            self._force_sensor = KunweiController(
                port=self.force_port,
                baudrate=self.force_baudrate,
                mode=self.force_mode,
                unit=self.force_unit,
                timeout=self.force_timeout,
                zero_samples=self.force_zero_samples,
            )
            self._force_sensor.zero_sensor()
        except Exception as exc:
            raise RuntimeError(
                "Unable to initialise the Kunwei force sensor; set "
                "ddpg.force_source: rtde only when RTDE TCP force is deliberately used"
            ) from exc

        self._force_stop.clear()
        self._force_error = None
        self._force_thread = threading.Thread(
            target=self._force_worker, name="UR5e-Kunwei-force", daemon=True
        )
        self._force_thread.start()
        deadline = time.monotonic() + self.force_startup_timeout
        while self._force_latest is None and time.monotonic() < deadline:
            if self._force_error is not None:
                raise RuntimeError("Kunwei force acquisition did not start") from self._force_error
            time.sleep(0.01)
        if self._force_latest is None:
            raise TimeoutError("Timed out waiting for the first Kunwei force sample")

    def _force_worker(self) -> None:
        while not self._force_stop.is_set():
            try:
                sample = np.asarray(self._force_sensor.get_data(), dtype=np.float32)
                if sample.shape != (6,) or not np.all(np.isfinite(sample)):
                    raise RuntimeError(f"invalid force sample shape/value: {sample}")
                with self._force_lock:
                    self._force_latest = sample.copy()
                    self._force_timestamp = time.monotonic()
                    self._force_seq.append(sample.copy())
            except BaseException as exc:
                self._force_error = exc
                self._force_stop.wait(min(self.force_timeout, 0.05))

    def _stop_force_sensor(self) -> None:
        self._force_stop.set()
        if self._force_thread is not None and self._force_thread.is_alive():
            self._force_thread.join(timeout=2.0)
        self._force_thread = None
        sensor, self._force_sensor = self._force_sensor, None
        if sensor is not None:
            try:
                sensor.close()
            except Exception:
                logger.debug("Force sensor close failed", exc_info=True)

    def _force_sample(self) -> np.ndarray:
        if self.force_source == "rtde":
            state = self.adapter._robot.get_state() if self.adapter._robot is not None else {}
            sample = None if not state else state.get("tcp_force")
            if sample is None:
                raise RuntimeError("RTDE did not provide tcp_force")
            sample = np.asarray(sample, dtype=np.float32)
        else:
            if self._force_error is not None:
                raise RuntimeError(f"force acquisition failed: {self._force_error}")
            with self._force_lock:
                sample = None if self._force_latest is None else self._force_latest.copy()
                timestamp = self._force_timestamp
            if sample is None or time.monotonic() - timestamp > self.force_timeout:
                raise RuntimeError("Kunwei force data is unavailable or stale")
        if sample.shape != (6,) or not np.all(np.isfinite(sample)):
            raise RuntimeError(f"invalid six-axis force sample: {sample}")
        return sample

    @staticmethod
    def _pose_matrix(pose: np.ndarray) -> np.ndarray:
        pose = np.asarray(pose, dtype=np.float64)
        matrix = np.eye(4, dtype=np.float64)
        matrix[:3, :3] = Rotation.from_rotvec(pose[3:]).as_matrix()
        matrix[:3, 3] = pose[:3]
        return matrix

    def _relative_pose(self, pose: Optional[np.ndarray] = None) -> np.ndarray:
        if pose is None:
            state = self.adapter._robot.get_state() if self.adapter._robot is not None else {}
            pose = state.get("eef_pose") if state else None
        if pose is None:
            raise RuntimeError("UR5e has no TCP pose")
        relative = inv(self._pose_matrix(self._episode_origin)) @ self._pose_matrix(pose)
        return np.concatenate((relative[:3, 3], Rotation.from_matrix(relative[:3, :3]).as_rotvec()))

    def _check_base_safety_fence(self, pose: Any) -> None:
        """Match PegInHole's per-axis XYZ fence in the RTDE base frame."""
        actual = np.asarray(pose, dtype=np.float64)
        if actual.shape != (6,) or not np.all(np.isfinite(actual)):
            raise RuntimeError(f"invalid UR5e TCP pose: {actual}")
        offset = actual[:3] - self._episode_origin[:3]
        if np.any(np.abs(offset) > self.safety_fence):
            raise _EpisodeSafetyLimit(
                f"UR5e base-frame safety fence exceeded: offset={offset}, "
                f"limit={self.safety_fence}m"
            )

    def _check_search_limits(self, relative: np.ndarray) -> None:
        """Check the post-motion force and displacement used by PegInHole.step."""
        self._check_force_limit(self.force_threshold)
        self._check_search_displacement(relative)

    def _check_search_displacement(self, relative: np.ndarray) -> None:
        if np.any(np.abs(relative[:2]) > self.hole_range_threshold):
            raise _EpisodeSafetyLimit(
                f"UR5e XY hole range exceeded: offset={relative[:2]}, "
                f"limit={self.hole_range_threshold}m"
            )
        if relative[2] < self.wrong_direction_threshold:
            raise _EpisodeSafetyLimit(
                f"UR5e Z moved backward: offset={relative[2]}, "
                f"limit={self.wrong_direction_threshold}m"
            )

    def _check_force_limit(self, threshold: float) -> np.ndarray:
        force = self._force_sample()
        if np.any(np.abs(force[:3]) >= threshold):
            raise _EpisodeSafetyLimit(
                f"UR5e force threshold exceeded: force={force[:3]}, "
                f"limit={threshold}N"
            )
        return force

    def _reset_admittance(self, *, insertion: bool = False) -> None:
        # ``PegInHole`` keeps the admittance integrator alive across policy
        # actions and only resets it at an episode boundary.  The first
        # control cycle seeds the target velocity from that action's desired
        # TCP velocity (see ``_admittance_velocity``).
        self._admittance_v = None
        self._admittance_p = np.zeros(6, dtype=np.float64)
        self._admittance_d_active = (
            self.insert_admittance_d if insertion else self.admittance_d
        )

    def _close_gripper_on_start(self) -> None:
        """Replicate ddpg_client's initial grip-switch action.

        ``gripper_target_position`` uses the legacy DH range 0..1000
        (0=closed, 1000=open), while :class:`DHGripper` accepts metres.
        """
        if not self.grip_switch_on_start:
            return
        gripper = self.adapter._gripper
        if gripper is None:
            raise RuntimeError(
                "ddpg.grip_switch_on_start is enabled but no DH gripper is configured"
            )

        target_m = (
            self.gripper_target_position / 1000.0 * float(gripper.max_width)
        )
        logger.info(
            "Closing DH gripper at startup: target=%d/1000 (%.4fm), speed=%d, force=%d",
            self.gripper_target_position,
            target_m,
            self.gripper_speed,
            self.gripper_force,
        )
        gripper.grip_and_wait(
            target_m,
            speed_pct=self.gripper_speed,
            force_pct=self.gripper_force,
            timeout_s=self.gripper_grip_timeout,
            require_object=self.gripper_require_object,
        )
        if self.gripper_settle_time:
            time.sleep(self.gripper_settle_time)
        logger.info("DH gripper startup close completed.")

    def start_local_admittance(self) -> None:
        """Start local force acquisition used by the R2C action path.

        ``SyncRobotClient`` supplies policy actions through R2C.  No network
        client is created here.
        """
        if self._started.is_set():
            return
        self._stop_event.clear()
        self._episodes = 0
        self._deployment_count = 0
        self._episode_reset_pending = False
        self._deployment_complete.clear()
        self._start_force_sensor()
        state = self.adapter._robot.get_state() if self.adapter._robot is not None else {}
        if not state or state.get("eef_pose") is None:
            self._stop_force_sensor()
            raise RuntimeError("UR5e has no TCP pose to initialise admittance")
        self._close_gripper_on_start()
        self._reset_episode()
        self._started.set()

    def stop_local_admittance(self) -> None:
        """Stop local sensor/motion resources without closing the R2C session."""
        self._stop_event.set()
        self._stop_speed()
        self._stop_force_sensor()
        self._started.clear()

    def execute_cloud_action(self, command: Mapping[str, Any]) -> None:
        """Execute one R2C minimal-infer action through admittance control."""
        if self._stop_event.is_set() or self._deployment_complete.is_set():
            return
        action = command.get("action")
        if action is None:
            logger.debug("R2C action has no 'action' extension; dropping step")
            return
        try:
            done, success = self._execute_action(action)
        except Exception:
            if not self.repeat_episodes:
                raise
            logger.exception("UR5e episode action failed; returning to origin")
            done, success = True, False
        self._deployment_count += 1
        logger.info(
            "UR5e deployment action %d/%d completed",
            self._deployment_count,
            self.max_steps if self.repeat_episodes else self.max_deployments,
        )
        if self.repeat_episodes:
            if not done and self._deployment_count < self.max_steps:
                return
            reason = "completed" if success else "failed" if done else "step limit"
            self._complete_repeating_episode(reason)
            return
        if self._deployment_count < self.max_deployments:
            return

        # Latch completion before moving home. If return-home fails or times
        # out, the edge client must still discard queued policy actions and
        # stop instead of allowing inference control to resume.
        self._deployment_complete.set()
        logger.info(
            "UR5e deployment limit reached (%d actions)",
            self.max_deployments,
        )
        if self.return_to_origin_on_limit:
            self._return_to_origin_exact()

    def _complete_repeating_episode(self, reason: str) -> None:
        logger.info(
            "UR5e episode %d %s after %d actions; returning to origin",
            self._episodes + 1,
            reason,
            self._deployment_count,
        )
        try:
            self._return_to_origin_exact()
            self._reset_episode(move_to_origin=False)
        except Exception:
            # Never resume policy motion if the return or sensor reset failed.
            self._deployment_complete.set()
            raise
        self._episodes += 1
        self._deployment_count = 0
        self._episode_reset_pending = True

    def _return_to_origin_exact(self) -> None:
        """Stop admittance motion and return to the configured RTDE origin."""
        robot = self.adapter._robot
        if robot is None:
            raise RuntimeError("UR5e is unavailable for deployment return-home")

        self._stop_speed()
        self._reset_admittance()
        target = self._episode_origin.copy()
        self.adapter._commanded_eef_pose = target.copy()
        logger.info("Returning UR5e to deployment origin: %s", target.tolist())
        robot.send_waypoint(target, time.time() + 1.0)

        deadline = time.monotonic() + self.return_timeout_s
        last_position_error = float("inf")
        last_rotation_error = float("inf")
        last_speed_norm = float("inf")
        while time.monotonic() < deadline and not self._stop_event.is_set():
            state = robot.get_state()
            actual = state.get("eef_pose") if state else None
            if actual is None:
                time.sleep(0.02)
                continue
            actual_pose = np.asarray(actual, dtype=np.float64)
            if actual_pose.shape != (6,) or not np.all(np.isfinite(actual_pose)):
                time.sleep(0.02)
                continue

            speed = np.asarray(
                state.get("tcp_speed", np.zeros(6)), dtype=np.float64
            )
            if speed.shape != (6,) or not np.all(np.isfinite(speed)):
                speed = np.full(6, np.inf, dtype=np.float64)

            last_position_error = float(
                np.linalg.norm(actual_pose[:3] - target[:3])
            )
            last_rotation_error = float(
                (
                    Rotation.from_rotvec(target[3:]).inv()
                    * Rotation.from_rotvec(actual_pose[3:])
                ).magnitude()
            )
            last_speed_norm = float(np.linalg.norm(speed))
            if (
                last_position_error <= self.return_position_tolerance_m
                and last_rotation_error <= self.return_rotation_tolerance_rad
                and last_speed_norm <= 1e-3
            ):
                logger.info(
                    "UR5e returned to deployment origin "
                    "(position_error=%.6fm, rotation_error=%.6frad)",
                    last_position_error,
                    last_rotation_error,
                )
                return
            time.sleep(0.02)

        raise TimeoutError(
            "Timed out returning UR5e to deployment origin: "
            f"position_error={last_position_error:.6f}m, "
            f"rotation_error={last_rotation_error:.6f}rad, "
            f"tcp_speed_norm={last_speed_norm:.6f}"
        )

    def _admittance_velocity(
        self,
        v_des_tcp: np.ndarray,
        *,
        insertion: bool = False,
        lock_xy: bool = False,
    ) -> np.ndarray:
        state = self.adapter._robot.get_state() if self.adapter._robot is not None else {}
        pose = state.get("eef_pose") if state else None
        speed = state.get("tcp_speed") if state else None
        if pose is None:
            raise RuntimeError("UR5e has no TCP pose for admittance")
        pose = np.asarray(pose, dtype=np.float64)
        self._check_base_safety_fence(pose)
        rotation = Rotation.from_rotvec(pose[3:]).as_matrix()
        speed = np.asarray(speed if speed is not None else np.zeros(6), dtype=np.float64)
        if speed.shape != (6,):
            raise RuntimeError("UR5e tcp_speed is not six-dimensional")
        v_cur_tcp = np.concatenate((rotation.T @ speed[:3], rotation.T @ speed[3:]))
        threshold = self.force_threshold_insert if insertion else (
            self.force_threshold_withdraw if lock_xy else self.force_threshold
        )
        force = self._check_force_limit(threshold)
        f_adm = force.copy()
        if lock_xy:
            f_adm[:2] = 0.0
        else:
            f_adm[:2] *= self.force_xy_sign
        if self._admittance_v is None:
            self._admittance_v = np.asarray(v_des_tcp, dtype=np.float64).copy()
            if self._admittance_p is None:
                self._admittance_p = np.zeros(6, dtype=np.float64)
        # PegInHole initialises one Admittance instance with
        # SEARCH_ADMITTANCE_KWARGS and does not switch to the separately
        # declared INSERT_ADMITTANCE_KWARGS during insert_plug().
        d = self.admittance_d
        a_tar = (f_adm - d * (v_cur_tcp - v_des_tcp)) / self.admittance_m
        self._admittance_v = self._admittance_v + a_tar * self.admittance_dt
        self._admittance_p = self._admittance_p + self._admittance_v * self.admittance_dt
        v_tar = self._admittance_v.copy()
        if lock_xy:
            v_tar[:2] = 0.0
            v_tar[2] = min(float(v_des_tcp[2]), 0.0)
        elif insertion:
            v_tar[:2] = np.clip(
                v_tar[:2],
                -self.insertion_xy_velocity_limit,
                self.insertion_xy_velocity_limit,
            )
            force_span = max(
                self.force_threshold_insert - self.insertion_force_slowdown,
                1e-6,
            )
            feed_ratio = np.clip(
                (self.force_threshold_insert - abs(float(force[2]))) / force_span,
                0.0,
                1.0,
            )
            v_tar[2] = max(v_tar[2], self.min_insertion_velocity * feed_ratio)
        v_tar[3:] = 0.0
        return np.concatenate((rotation @ v_tar[:3], rotation @ v_tar[3:]))

    def _send_speed(self, speed_base: np.ndarray) -> None:
        robot = self.adapter._robot
        if robot is None:
            raise RuntimeError("UR5e robot is disconnected")
        send_speed = getattr(robot, "send_speedl", None)
        if send_speed is None:
            raise RuntimeError("RTDE controller lacks send_speedl support")
        send_speed(speed_base, acceleration=0.25)

    def _stop_speed(self) -> None:
        # ``stop_local_admittance`` sets this event before stopping the
        # sensor/robot resources.  The RTDE control thread will be stopped by
        # the parent adapter immediately afterwards, so enqueueing a final
        # speedStop here can race with a pendant/URCap script that has already
        # exited and produces the native "RTDE control script is not
        # running!" warning.
        if self._stop_event.is_set():
            return
        robot = self.adapter._robot
        if robot is not None and hasattr(robot, "speed_stop"):
            try:
                robot.speed_stop()
            except Exception:
                logger.debug("Unable to stop UR5e speed command", exc_info=True)

    def _move_low_level(
        self,
        v_des_tcp: np.ndarray,
        *,
        insertion: bool = False,
        lock_xy: bool = False,
    ) -> np.ndarray:
        speed_base = self._admittance_velocity(
            np.asarray(v_des_tcp, dtype=np.float64),
            insertion=insertion,
            lock_xy=lock_xy,
        )
        self._send_speed(speed_base)
        state = self.adapter._robot.get_state()
        pose = state.get("eef_pose") if state else None
        if pose is None:
            raise RuntimeError("UR5e has no TCP pose after motion")
        self._check_base_safety_fence(pose)
        if insertion or lock_xy:
            threshold = (
                self.force_threshold_insert if insertion else self.force_threshold_withdraw
            )
            self._check_force_limit(threshold)
        return self._relative_pose(np.asarray(pose, dtype=np.float64))

    def _camera_image(self) -> np.ndarray:
        camera = next(
            (cam for cam in self.adapter._cameras if cam.name == self.image_camera),
            self.adapter._cameras[0] if self.adapter._cameras else None,
        )
        if camera is None:
            raise RuntimeError("DDPG inference requires at least one configured camera")
        frame = camera.get_latest_frame()
        if frame is None:
            raise RuntimeError("DDPG inference camera has not produced a frame yet")
        get_timestamp = getattr(camera, "get_latest_timestamp", None)
        if callable(get_timestamp):
            timestamp = float(get_timestamp())
            # The shared RealSense camera stamps frames with time.monotonic().
            if timestamp <= 0 or time.monotonic() - timestamp > self.observation_timeout:
                raise RuntimeError("DDPG inference camera frame is stale")
            if timestamp < self._image_not_before:
                raise RuntimeError(
                    "DDPG inference camera has no fresh frame after reset yet"
                )
            if timestamp <= self._last_image_timestamp:
                raise RuntimeError(
                    "DDPG inference camera has not produced a new frame yet"
                )
            self._last_image_timestamp = timestamp
        image = np.asarray(frame)
        if image.ndim not in (2, 3):
            raise ValueError(f"Expected camera image HxW or HxWx3, got {image.shape}")
        top, left = self.image_top, self.image_left
        bottom, right = top + self.image_height, left + self.image_width
        if top < 0 or left < 0 or bottom > image.shape[0] or right > image.shape[1]:
            raise ValueError(
                "DDPG image crop is outside the camera frame: "
                f"top={top}, left={left}, height={self.image_height}, "
                f"width={self.image_width}, frame={image.shape}"
            )
        return self._apply_mask(self._to_gray(image[top:bottom, left:right]))

    @staticmethod
    def _to_gray(image: np.ndarray) -> np.ndarray:
        if image.ndim == 2:
            return np.asarray(image, dtype=np.uint8)
        try:
            import cv2
            return cv2.cvtColor(image[..., :3], cv2.COLOR_BGR2GRAY)
        except ImportError:
            return np.asarray(image[..., :3].mean(axis=2), dtype=np.uint8)

    def _apply_mask(self, image: np.ndarray) -> np.ndarray:
        image = np.ascontiguousarray(image, dtype=np.uint8)
        if not self.use_image_mask:
            return image
        if self._mask is None:
            if not self.mask_img_path:
                raise ValueError("ddpg.mask_img_path is required when use_image_mask is true")
            try:
                import cv2
                self._mask = cv2.imread(self.mask_img_path, cv2.IMREAD_GRAYSCALE)
            except ImportError as exc:
                raise RuntimeError("OpenCV is required for ddpg image masks") from exc
            if self._mask is None:
                raise ValueError(f"Unable to read DDPG image mask: {self.mask_img_path}")
        if self._mask.shape != image.shape:
            raise ValueError(
                f"DDPG image mask shape {self._mask.shape} does not match {image.shape}"
            )
        return np.where(self._mask >= 200, 128, image).astype(np.uint8)

    def _observation(self) -> dict[str, np.ndarray]:
        sample = self._force_sample()
        if self.force_source == "rtde":
            with self._force_lock:
                self._force_seq.append(sample.copy())
        with self._force_lock:
            history = list(self._force_seq)
        if not history:
            history = [sample.copy()]
        if len(history) < self.ft_seq_len:
            history = [history[0].copy()] * (self.ft_seq_len - len(history)) + history
        force = np.asarray(history[-self.ft_seq_len:], dtype=np.float32)
        if np.max(np.abs(force[-1, :3])) >= self.force_threshold:
            raise _EpisodeSafetyLimit("UR5e force safety threshold exceeded")
        state = self.adapter._robot.get_state() if self.adapter._robot is not None else {}
        actual_pose = state.get("eef_pose") if state else None
        if actual_pose is None:
            raise RuntimeError("UR5e has no TCP pose for observation")
        self._check_base_safety_fence(actual_pose)
        pose = self._relative_pose(np.asarray(actual_pose, dtype=np.float64))
        self._check_search_displacement(pose)
        speed = np.asarray(
            state.get("tcp_speed", np.zeros(6)) if state else np.zeros(6),
            dtype=np.float32,
        )
        if speed.shape != (6,) or not np.all(np.isfinite(speed)):
            raise RuntimeError("UR5e tcp_speed is not six-dimensional")
        return {
            "img": self._camera_image(),
            "ft_seq": force,
            "pose": np.asarray(pose, dtype=np.float32),
            "speed": speed,
        }

    def _execute_action(self, action: Any) -> tuple[bool, bool]:
        """Execute one policy action through the local admittance loop.

        Returns ``(episode_done, success)``.  This mirrors the local
        ``PegInHole.step`` contract used by ``run_inference_client`` while
        keeping all robot I/O inside the SDK adapter.
        """
        value = float(np.asarray(action, dtype=np.float32).reshape(-1)[0])
        value = float(np.clip(value, -1.0, 1.0))
        angle = np.pi * value
        v_des_tcp = np.array(
            [
                np.cos(angle) * self.velocity_scale,
                np.sin(angle) * self.velocity_scale,
                self.insertion_velocity,
                0.0,
                0.0,
                0.0,
            ],
            dtype=np.float64,
        )
        done = False
        success = False
        failure = False
        try:
            for _ in range(self.max_moves_per_step):
                if self._stop_event.is_set():
                    break
                relative = self._move_low_level(v_des_tcp)
                self._check_search_limits(relative)
                if self.repeat_episodes and self._deployment_count + 1 >= self.max_steps:
                    done = True
                    break
                if relative[2] > self.jud_insert:
                    done, success = self._insert_plug()
                    break
                time.sleep(max(0.0, self.admittance_dt))
            # Reaching max_moves_per_step is only the end of this policy
            # action.  The standalone environment requests another action
            # unless a safety/episode condition was met.
        except Exception as exc:
            failure = True
            logger.error("DDPG action execution failed: %s", exc, exc_info=True)
        finally:
            self._stop_speed()
        if failure and not done:
            # PegInHole resets the admittance integrator before the protective
            # withdrawal following a search failure.
            self._reset_admittance()
            try:
                self._withdraw_from_hole()
            except Exception as exc:
                logger.error("DDPG withdrawal after failure failed: %s", exc)
            done = True
        return done, success

    def _insert_plug(self) -> tuple[bool, bool]:
        v_insert = np.array(
            [0.0, 0.0, self.insertion_velocity, 0.0, 0.0, 0.0],
            dtype=np.float64,
        )
        done, success = True, False
        try:
            for _ in range(self.max_moves_in_insert):
                if self._stop_event.is_set():
                    break
                relative = self._move_low_level(v_insert, insertion=True)
                if np.any(np.abs(relative[:3]) > self.safety_fence):
                    break
                if relative[2] >= self.insert_depth:
                    success = True
                    break
                time.sleep(max(0.0, self.admittance_dt))
        finally:
            self._stop_speed()
            # The original PegInHole environment always retracts after an
            # insertion attempt, including successful insertion, before the
            # next remote action/episode reset.
            try:
                if not self._stop_event.is_set():
                    time.sleep(1.0)
                self._withdraw_from_hole()
            except Exception as exc:
                logger.error("DDPG withdrawal after insertion failed: %s", exc)
                success = False
        return done, success

    def _withdraw_from_hole(self) -> None:
        v_back = np.array(
            [0.0, 0.0, self.plug_out_velocity, 0.0, 0.0, 0.0],
            dtype=np.float64,
        )
        try:
            for _ in range(self.max_moves_in_insert):
                if self._stop_event.is_set():
                    break
                relative = self._move_low_level(v_back, lock_xy=True)
                if relative[2] < 0.0:
                    break
                time.sleep(max(0.0, self.admittance_dt))
        finally:
            self._stop_speed()

    def _reset_episode(self, *, move_to_origin: bool = True) -> None:
        # The first reset happens before this runner has sent any speedL
        # command.  Enqueuing speedStop during initialisation is unnecessary
        # and can race with the RTDE control script startup, which makes
        # ur-rtde print "RTDE control script is not running!".  Later episode
        # resets still stop the previous speed command before moving home.
        if self._episodes > 0:
            self._stop_speed()
        self._reset_admittance()
        with self._force_lock:
            self._force_seq.clear()
        self._last_image_timestamp = float("-inf")
        if move_to_origin and self.reset_to_origin and self.adapter._robot is not None:
            target = self._episode_origin.copy()
            # PegInHole.reset() uses the exact RT origin for the first reset
            # and a ±3 mm XY perturbation on later episode resets.
            if self._episodes > 0 and self.reset_xy_range > 0:
                target[:2] += np.random.uniform(
                    -self.reset_xy_range, self.reset_xy_range, size=2
                )
            self.adapter._commanded_eef_pose = target.copy()
            self.adapter._robot.send_waypoint(
                target, time.time() + 1.0
            )
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline and not self._stop_event.is_set():
                state = self.adapter._robot.get_state()
                speed = np.asarray(
                    state.get("tcp_speed", np.zeros(6)), dtype=np.float64
                )
                if np.linalg.norm(speed) <= 1e-3:
                    break
                time.sleep(0.02)
        if self.force_source == "kunwei" and self._force_sensor is not None:
            self._force_sensor.zero_sensor()
            # zero_sensor() holds the sensor lock while the worker may still
            # have published pre-zero samples; discard those before warming
            # the post-reset sequence, matching GetFTWorker's clear-on-zero.
            with self._force_lock:
                self._force_seq.clear()
            deadline = time.monotonic() + self.force_startup_timeout
            while not self._stop_event.is_set():
                with self._force_lock:
                    history_size = len(self._force_seq)
                if history_size >= self.ft_seq_len:
                    break
                if self._force_error is not None:
                    raise RuntimeError("Kunwei force history did not recover") from self._force_error
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for a full Kunwei force sequence")
                time.sleep(0.01)
        self._image_not_before = time.monotonic()


@dataclass
class UR5eHardwareAdapter(_StandardUR5eHardwareAdapter):
    """UR5e adapter with R2C cloud actions and local DDPG-style admittance."""

    _ddpg_runner: Optional[_MinimalDDPGRunner] = field(
        default=None, init=False, repr=False
    )
    _ddpg_enabled: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        raw = self.config.get("ddpg", {})
        self._ddpg_config = dict(raw) if isinstance(raw, Mapping) else {}
        self._ddpg_enabled = _as_bool(self._ddpg_config.get("enabled"), False)

    def connect(self) -> None:
        if self._connected:
            return
        # Check the local control parameters before opening any hardware.
        runner = _MinimalDDPGRunner(self, self._ddpg_config) if self._ddpg_enabled else None
        super().connect()
        if runner is not None:
            self._ddpg_runner = runner
            try:
                runner.start_local_admittance()
            except BaseException:
                self.disconnect()
                raise
            logger.info(
                "UR5e R2C minimal-infer enabled; using build_session() "
                "for observations/actions and local admittance for RTDE"
            )

    def disconnect(self) -> None:
        try:
            if self._ddpg_runner is not None:
                self._ddpg_runner.stop_local_admittance()
        finally:
            self._ddpg_runner = None
            super().disconnect()

    def get_observation(self) -> Mapping[str, Any]:
        observation = dict(super().get_observation())
        if self._robot is not None:
            state = self._robot.get_state()
            force = state.get("tcp_force") if state else None
            if force is not None:
                observation["tcp_force"] = np.asarray(force, dtype=np.float32)
        if self._ddpg_runner is not None and self._ddpg_enabled:
            # These four raw keys are mapped to R2C extensions by the robot
            # YAML.  A transient camera frame is allowed to make this tick
            # incomplete; ConfigurableDeviceTranslator will retry next tick.
            try:
                minimal = self._ddpg_runner._observation()
            except _EpisodeSafetyLimit as exc:
                # A stop command can finish after the action boundary.  If a
                # measured limit is crossed then, reset before publishing the
                # next observation.  Count==0 prevents repeated resets while
                # an unsafe reading persists at the new episode origin.
                if self._ddpg_runner.repeat_episodes and self._ddpg_runner._deployment_count:
                    self._ddpg_runner._complete_repeating_episode(str(exc))
                raise
            observation.update(minimal)
            observation["force"] = np.asarray(minimal["ft_seq"][-1], dtype=np.float32)
        return observation

    def send_action(self, command: Mapping[str, Any]) -> None:
        if self._ddpg_enabled and self._ddpg_runner is not None:
            self._ddpg_runner.execute_cloud_action(command)
            return
        super().send_action(command)

    def inference_complete(self) -> bool:
        runner = self._ddpg_runner
        return bool(runner is not None and runner.deployment_complete)

    def consume_episode_reset(self) -> bool:
        runner = self._ddpg_runner
        if runner is None or not runner._episode_reset_pending:
            return False
        runner._episode_reset_pending = False
        return True


def create_ur5e_adapter(
    config: Mapping[str, Any], **extra_kwargs: Any
) -> UR5eHardwareAdapter:
    """Entry-point factory used by ``hardware.type: ur5e_rtde_admit``."""
    return UR5eHardwareAdapter(config=dict(config))


__all__ = ["UR5eHardwareAdapter", "create_ur5e_adapter"]
