"""UR5e robot controller via RTDE protocol."""
import time
import threading
import queue
import enum
import logging
from typing import Optional
import numpy as np
import scipy.interpolate as si
import scipy.spatial.transform as st

from cloudrobo_r2c.robots.ur5e.robot_base import RobotController

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Precise timing utility (inlined to avoid extra dependency)
# ---------------------------------------------------------------------------

def _precise_wait(t_end: float, slack_time: float = 0.001, time_func=time.monotonic):
    """Wait until monotonic time reaches t_end with minimal jitter."""
    t_start = time_func()
    t_wait = t_end - t_start
    if t_wait > 0:
        t_sleep = t_wait - slack_time
        if t_sleep > 0:
            time.sleep(t_sleep)
        while time_func() < t_end:
            pass


# ---------------------------------------------------------------------------
# Pose trajectory interpolator
# ---------------------------------------------------------------------------

def _pose_distance(a, b):
    """Return (position_distance, rotation_distance) between two 6D poses."""
    pos_dist = np.linalg.norm(b[:3] - a[:3])
    rot_a = st.Rotation.from_rotvec(a[3:])
    rot_b = st.Rotation.from_rotvec(b[3:])
    rot_dist = (rot_b * rot_a.inv()).magnitude()
    return pos_dist, rot_dist


class PoseTrajectoryInterpolator:
    """Interpolates 6D poses over time: linear position + Slerp rotation."""

    def __init__(self, times: np.ndarray, poses: np.ndarray):
        times = np.asarray(times, dtype=np.float64)
        poses = np.asarray(poses, dtype=np.float64)

        if len(times) == 1:
            self._single = True
            self._times = times
            self._poses = poses
        else:
            self._single = False
            pos = poses[:, :3]
            rot = st.Rotation.from_rotvec(poses[:, 3:])
            self._pos_interp = si.interp1d(times, pos, axis=0, assume_sorted=True)
            self._rot_interp = st.Slerp(times, rot)

    @property
    def times(self):
        return self._times if self._single else self._pos_interp.x

    @property
    def poses(self):
        if self._single:
            return self._poses
        pos = self._pos_interp(self._pos_interp.x)
        rot = self._rot_interp(self._pos_interp.x).as_rotvec()
        return np.hstack([pos, rot])

    def trim(self, start_t: float, end_t: float):
        """Return a new interpolator covering only [start_t, end_t]."""
        t = self.times
        keep = t[(start_t < t) & (t < end_t)]
        all_t = np.unique(np.concatenate([[start_t], keep, [end_t]]))
        return PoseTrajectoryInterpolator(all_t, self(all_t))

    def schedule_waypoint(self, pose, schedule_time, max_pos_speed=np.inf,
                          max_rot_speed=np.inf, curr_time=None,
                          last_waypoint_time=None):
        """Schedule a waypoint at the given schedule_time, with speed limits."""
        if curr_time is not None and schedule_time <= curr_time:
            return self

        start_time = max(curr_time or self.times[0], self.times[0])
        end_time = min(schedule_time, self.times[-1])
        if last_waypoint_time is not None:
            end_time = max(last_waypoint_time, curr_time or 0)
        end_time = min(end_time, schedule_time)
        start_time = min(start_time, end_time)

        trimmed = self.trim(start_time, end_time)
        end_pose = trimmed(end_time)
        pos_d, rot_d = _pose_distance(end_pose, pose)
        duration = max(schedule_time - end_time, pos_d / max_pos_speed, rot_d / max_rot_speed)

        new_times = np.append(trimmed.times, [end_time + duration])
        new_poses = np.vstack([trimmed.poses, pose])
        return PoseTrajectoryInterpolator(new_times, new_poses)

    def __call__(self, t):
        scalar = np.isscalar(t)
        t_arr = np.atleast_1d(t)
        if self._single:
            out = np.tile(self._poses[0], (len(t_arr), 1))
        else:
            t_arr = np.clip(t_arr, self.times[0], self.times[-1])
            out = np.zeros((len(t_arr), 6))
            out[:, :3] = self._pos_interp(t_arr)
            out[:, 3:] = self._rot_interp(t_arr).as_rotvec()
        return out[0] if scalar else out


# ---------------------------------------------------------------------------
# RTDE Robot Controller
# ---------------------------------------------------------------------------

class _Command(enum.Enum):
    STOP = 0
    SERVOL = 1
    SCHEDULE_WAYPOINT = 2
    MOVEJ = 3
    SPEEDL = 4
    SPEED_STOP = 5


class _MotionMode(enum.Enum):
    """Motion primitive currently owning the UR controller."""

    SERVO = "servo"
    SPEED = "speed"


class RTDEUR5eController(RobotController, threading.Thread):
    """UR5e robot arm controlled via RTDE protocol.

    Runs a high-frequency control loop (500 Hz) in a background thread.
    The main thread sends waypoints and reads state through thread-safe APIs.
    """

    def __init__(
        self,
        robot_ip: str,
        frequency: int = 500,
        lookahead_time: float = 0.1,
        gain: int = 300,
        max_pos_speed: float = 0.25,
        max_rot_speed: float = 0.6,
        tcp_offset: float = 0.21,
        init_joints: np.ndarray = None,
        verbose: bool = True,
        use_external_urcap: bool = False,
        ur_cap_port: int = 50002,
    ):
        threading.Thread.__init__(self, name="RTDEControl", daemon=True)
        self.robot_ip = robot_ip
        self.frequency = frequency
        self.lookahead_time = lookahead_time
        self.gain = gain
        self.max_pos_speed = max_pos_speed
        self.max_rot_speed = max_rot_speed
        self.tcp_offset = tcp_offset
        self.init_joints = init_joints
        self.verbose = verbose
        # False uses ur-rtde's default mode, which uploads its control script
        # and therefore requires Remote Control on the pendant.  True is for
        # a manually running External Control URCap program.
        self.use_external_urcap = bool(use_external_urcap)
        self.ur_cap_port = int(ur_cap_port)
        if self.ur_cap_port <= 0 or self.ur_cap_port > 65535:
            raise ValueError("ur_cap_port must be between 1 and 65535")

        self._cmd_queue = queue.Queue(maxsize=256)
        self._state_lock = threading.Lock()
        self._latest_state: dict = {}
        self._ready = threading.Event()
        # ``_ready`` means that the first control cycle completed
        # successfully.  ``_startup_done`` wakes connect() on both success
        # and failure, while ``_error`` carries the actual exception out of
        # the background thread.
        self._startup_done = threading.Event()
        self._error: Optional[BaseException] = None
        self._stop_event = threading.Event()

    # ---- public RobotController API ----

    def connect(self) -> bool:
        if self.is_alive():
            if self._ready.is_set():
                return True
            raise RuntimeError(
                f"UR5e control thread for {self.robot_ip} is already starting"
            )

        try:
            import rtde_control
            import rtde_receive
            self._rtde_c_mod = rtde_control
            self._rtde_r_mod = rtde_receive
        except ImportError:
            raise RuntimeError(
                "rtde_control/rtde_receive not installed. "
                "Install with: pip install ur-rtde"
            )

        self._ready.clear()
        self._startup_done.clear()
        self._error = None
        self._stop_event.clear()
        self.start()

        if not self._startup_done.wait(timeout=5):
            self.disconnect()
            raise RuntimeError(
                f"Timed out starting RTDE control script on UR5e at {self.robot_ip}"
            )

        error = self._error
        if error is not None or not self._ready.is_set() or not self.is_alive():
            self.disconnect()
            if error is not None:
                raise RuntimeError(
                    f"Failed to start RTDE control loop on UR5e at {self.robot_ip}: "
                    f"{error}"
                ) from error
            raise RuntimeError(
                f"RTDE control loop on UR5e at {self.robot_ip} stopped during startup"
            )
        return True

    def disconnect(self):
        if not self.is_alive():
            self._ready.clear()
            return
        try:
            self._cmd_queue.put_nowait({"cmd": _Command.STOP.value})
        except queue.Full:
            logger.debug("RTDE command queue full while disconnecting")
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout=3)
        self._ready.clear()

    def get_state(self) -> dict:
        with self._state_lock:
            return dict(self._latest_state)

    def send_waypoint(self, pose_6d: np.ndarray, target_time: float):
        pose_6d = np.asarray(pose_6d, dtype=np.float64)
        self._cmd_queue.put({
            "cmd": _Command.SCHEDULE_WAYPOINT.value,
            "target_pose": pose_6d,
            "target_time": target_time,
        })

    def servo_to(self, pose_6d: np.ndarray, duration: float = 0.1):
        pose_6d = np.asarray(pose_6d, dtype=np.float64)
        self._cmd_queue.put({
            "cmd": _Command.SERVOL.value,
            "target_pose": pose_6d,
            "duration": duration,
        })

    def move_joints(self, joints: np.ndarray, speed: float = 0.5, accel: float = 1.4):
        """Move to target joint positions via blocking moveJ, then resume servoL."""
        joints = np.asarray(joints, dtype=np.float64)
        self._cmd_queue.put({
            "cmd": _Command.MOVEJ.value,
            "joints": joints,
            "speed": speed,
            "accel": accel,
        })

    def send_speedl(self, speed_6d: np.ndarray, acceleration: float = 0.25):
        """Refresh a native RTDE ``speedL`` command.

        ``speed_6d`` uses SI units (m/s and rad/s).  The command is consumed
        by the controller thread on its next cycle and remains active until a
        new waypoint or :meth:`speed_stop` is received.
        """
        speed_6d = np.asarray(speed_6d, dtype=np.float64)
        if speed_6d.shape != (6,) or not np.all(np.isfinite(speed_6d)):
            raise ValueError("speed_6d must be a finite array with shape (6,)")
        if not np.isfinite(acceleration) or acceleration <= 0:
            raise ValueError("acceleration must be positive and finite")
        self._cmd_queue.put({
            "cmd": _Command.SPEEDL.value,
            "speed": speed_6d,
            "acceleration": float(acceleration),
        })

    def speed_stop(self, deceleration: float = 1.0):
        """Stop an active native ``speedL`` command."""
        if not np.isfinite(deceleration) or deceleration <= 0:
            raise ValueError("deceleration must be positive and finite")
        self._cmd_queue.put({
            "cmd": _Command.SPEED_STOP.value,
            "deceleration": float(deceleration),
        })

    @property
    def is_ready(self):
        return self._ready.is_set()

    @property
    def error(self) -> Optional[BaseException]:
        """Return the terminal exception from the control thread, if any."""
        return self._error

    @property
    def is_healthy(self) -> bool:
        """Whether the background RTDE control loop is still operational."""
        return self.is_alive() and self._ready.is_set() and self._error is None

    # ---- control loop (runs in background thread) ----

    def run(self):
        rtde_c = None
        rtde_r = None
        control_started = False
        motion_mode: Optional[_MotionMode] = None

        try:
            control_kwargs = {"hostname": self.robot_ip}
            if self.use_external_urcap:
                flag = getattr(
                    self._rtde_c_mod.RTDEControlInterface,
                    "FLAG_USE_EXT_UR_CAP",
                    None,
                )
                if flag is None:
                    raise RuntimeError(
                        "Installed ur-rtde does not expose FLAG_USE_EXT_UR_CAP; "
                        "upgrade ur-rtde or disable use_external_urcap"
                    )
                control_kwargs["flags"] = flag
            else:
                # Make the normal mode explicit.  ur-rtde currently enables
                # FLAG_UPLOAD_SCRIPT by default, but older Python bindings
                # used a different default.  Without this flag the control
                # object can connect while servoL later reports that its
                # control script is not running.
                control_kwargs["flags"] = getattr(
                    self._rtde_c_mod.RTDEControlInterface,
                    "FLAG_UPLOAD_SCRIPT",
                    0x01,
                )
            control_kwargs["ur_cap_port"] = self.ur_cap_port
            rtde_c = self._rtde_c_mod.RTDEControlInterface(**control_kwargs)
            control_started = True
            rtde_r = self._rtde_r_mod.RTDEReceiveInterface(hostname=self.robot_ip)
            rtde_c.setTcp([0, 0, self.tcp_offset, 0, 0, 0])

            if self.init_joints is not None:
                if self.verbose:
                    print(f"Moving to init joints: {self.init_joints}")
                rtde_c.moveJ(self.init_joints.tolist(), 0.5, 1.4)

            curr_pose = np.array(rtde_r.getActualTCPPose())
            curr_t = time.monotonic()
            interp = PoseTrajectoryInterpolator(
                times=np.array([curr_t]),
                poses=np.array([curr_pose]),
            )
            last_wp_time = curr_t

            dt = 1.0 / self.frequency
            t_start = time.monotonic()
            iter_idx = 0
            keep_running = True
            velocity_command = None
            velocity_acceleration = 0.25
            cube_diag = np.linalg.norm([1, 1, 1])

            def stop_active_motion(deceleration: float = 1.0) -> None:
                """Stop the motion primitive that currently owns the robot."""
                nonlocal motion_mode
                if motion_mode == _MotionMode.SERVO:
                    rtde_c.servoStop()
                elif motion_mode == _MotionMode.SPEED:
                    rtde_c.speedStop(deceleration)
                else:
                    return
                logger.debug(
                    "UR5e RTDE motion mode stopped: %s", motion_mode.value
                )
                motion_mode = None

            def reset_interpolator_from_actual_pose() -> None:
                """Resume position control from the pose reached in speed mode."""
                nonlocal interp, last_wp_time
                reset_time = time.monotonic()
                reset_pose = np.asarray(
                    rtde_r.getActualTCPPose(), dtype=np.float64
                )
                interp = PoseTrajectoryInterpolator(
                    times=np.array([reset_time]),
                    poses=np.array([reset_pose]),
                )
                last_wp_time = reset_time

            while keep_running and not self._stop_event.is_set():
                t_now = time.monotonic()

                if velocity_command is None:
                    cmd_pose = interp(t_now)
                    rtde_c.servoL(
                        cmd_pose, 0.5, 0.5, dt,
                        self.lookahead_time, self.gain,
                    )
                    if motion_mode != _MotionMode.SERVO:
                        logger.debug("UR5e RTDE motion mode started: servo")
                    motion_mode = _MotionMode.SERVO
                else:
                    rtde_c.speedL(
                        velocity_command.tolist(),
                        velocity_acceleration,
                        0.0,
                    )
                    if motion_mode != _MotionMode.SPEED:
                        logger.debug("UR5e RTDE motion mode started: speed")
                    motion_mode = _MotionMode.SPEED

                state = {
                    "eef_pose": np.array(rtde_r.getActualTCPPose()),
                    "tcp_speed": np.array(rtde_r.getActualTCPSpeed()),
                    "joint_positions": np.array(rtde_r.getActualQ()),
                    "joint_velocities": np.array(rtde_r.getActualQd()),
                    "timestamp": time.time(),
                }
                # UR RTDE exposes the six-axis TCP wrench in the same sample
                # as pose/joint state.  Keep this optional for older/mock
                # receive interfaces so the adapter remains usable without a
                # force sensor implementation.
                try:
                    state["tcp_force"] = np.array(
                        rtde_r.getActualTCPForce(), dtype=np.float64
                    )
                except (AttributeError, RuntimeError, TypeError, ValueError):
                    pass
                with self._state_lock:
                    self._latest_state = state

                try:
                    cmd = self._cmd_queue.get_nowait()
                except queue.Empty:
                    cmd = None

                if cmd is not None:
                    c = cmd["cmd"]
                    if c == _Command.STOP.value:
                        keep_running = False
                        break
                    elif c == _Command.SPEEDL.value:
                        # ur-rtde implements servoL and speedL with separate
                        # URScript motion threads.  Starting speedL while the
                        # servo thread is still active makes the controller
                        # report that another thread/process controls the
                        # robot, so explicitly release servo ownership first.
                        if motion_mode == _MotionMode.SERVO:
                            stop_active_motion()
                        velocity_command = np.asarray(
                            cmd["speed"], dtype=np.float64
                        )
                        velocity_acceleration = float(cmd["acceleration"])
                    elif c == _Command.SPEED_STOP.value:
                        was_speeding = motion_mode == _MotionMode.SPEED
                        if was_speeding:
                            stop_active_motion(float(cmd["deceleration"]))
                        velocity_command = None
                        if was_speeding:
                            # The old interpolator still describes the pose
                            # from before speedL.  Rebase it so the next
                            # servoL holds the pose where speed mode stopped
                            # instead of jumping back to a stale trajectory.
                            reset_interpolator_from_actual_pose()
                    elif c == _Command.SERVOL.value:
                        if motion_mode == _MotionMode.SPEED:
                            stop_active_motion()
                            reset_interpolator_from_actual_pose()
                        velocity_command = None
                        target = cmd["target_pose"]
                        dur = float(cmd["duration"])
                        schedule_now = time.monotonic()
                        t_insert = schedule_now + dt + dur
                        interp = interp.schedule_waypoint(
                            target, t_insert,
                            max_pos_speed=self.max_pos_speed * cube_diag,
                            max_rot_speed=self.max_rot_speed * cube_diag,
                            curr_time=schedule_now + dt,
                        )
                        last_wp_time = t_insert
                    elif c == _Command.SCHEDULE_WAYPOINT.value:
                        if motion_mode == _MotionMode.SPEED:
                            stop_active_motion()
                            reset_interpolator_from_actual_pose()
                        velocity_command = None
                        target = cmd["target_pose"]
                        target_time_global = float(cmd["target_time"])
                        schedule_now = time.monotonic()
                        target_time_mono = (
                            schedule_now - time.time() + target_time_global
                        )
                        interp = interp.schedule_waypoint(
                            target, target_time_mono,
                            max_pos_speed=self.max_pos_speed * cube_diag,
                            max_rot_speed=self.max_rot_speed * cube_diag,
                            curr_time=schedule_now + dt,
                            last_waypoint_time=last_wp_time,
                        )
                        last_wp_time = target_time_mono
                    elif c == _Command.MOVEJ.value:
                        velocity_command = None
                        joints = cmd["joints"]
                        speed = float(cmd["speed"])
                        accel = float(cmd["accel"])
                        if self.verbose:
                            print(f"[RTDE] moveJ to {joints}")
                        stop_active_motion()
                        rtde_c.moveJ(joints.tolist(), speed, accel)
                        curr_pose = np.array(rtde_r.getActualTCPPose())
                        curr_t = time.monotonic()
                        interp = PoseTrajectoryInterpolator(
                            times=np.array([curr_t]),
                            poses=np.array([curr_pose]),
                        )
                        last_wp_time = curr_t
                        if self.verbose:
                            print(f"[RTDE] moveJ complete, resuming servoL")

                _precise_wait(t_start + (iter_idx + 1) * dt)

                if iter_idx == 0:
                    self._ready.set()
                    self._startup_done.set()
                    if self.verbose:
                        print(f"[RTDE] Connected to UR5e at {self.robot_ip}")
                iter_idx += 1

        except Exception as e:
            self._error = e
            self._ready.clear()
            if self.verbose:
                print(f"[RTDE] Error: {e}")
            logger.exception("RTDE control loop failed for %s", self.robot_ip)
        finally:
            # A failed startup must wake connect(), but must never be marked
            # as ready.  Cleanup methods can themselves report that the
            # control script is not running, so each call is best-effort.
            if not self._startup_done.is_set():
                self._startup_done.set()
            if rtde_c is not None:
                cleanup_calls = []
                # A script can have stopped independently (teach pendant,
                # protective stop, or External Control program exit).  The
                # native ur-rtde methods print "RTDE control script is not
                # running!" before raising in that state, so ask the control
                # interface before sending shutdown commands.
                script_running = True
                is_program_running = getattr(rtde_c, "isProgramRunning", None)
                if callable(is_program_running):
                    try:
                        script_running = bool(is_program_running())
                    except Exception:
                        # Keep cleanup best-effort for old bindings that do
                        # not implement this status query reliably.
                        script_running = True
                if script_running and control_started:
                    if motion_mode == _MotionMode.SPEED:
                        cleanup_calls.append(("speedStop", (1.0,)))
                    elif motion_mode == _MotionMode.SERVO:
                        cleanup_calls.append(("servoStop", ()))
                    # The uploaded script belongs to this process.  An
                    # External Control URCap program is owned by the pendant;
                    # disconnecting must not try to stop that program.
                    if not self.use_external_urcap:
                        cleanup_calls.append(("stopScript", ()))
                cleanup_calls.append(("disconnect", ()))
                for method_name, args in cleanup_calls:
                    method = getattr(rtde_c, method_name, None)
                    if method is None:
                        continue
                    try:
                        method(*args)
                    except Exception:
                        logger.debug(
                            "RTDE cleanup %s failed for %s",
                            method_name,
                            self.robot_ip,
                            exc_info=True,
                        )
            if rtde_r is not None:
                try:
                    rtde_r.disconnect()
                except Exception:
                    logger.debug(
                        "RTDE receive cleanup failed for %s",
                        self.robot_ip,
                        exc_info=True,
                    )
            self._ready.clear()
            if self.verbose:
                if self._error is not None:
                    status = "failed"
                elif self._stop_event.is_set():
                    status = "stopped"
                else:
                    status = "exited"
                print(f"[RTDE] Control thread {status} for {self.robot_ip}")
