"""UR5e admission hardware additions layered over the original adapter.

Only connection setup and health checks differ from the stock adapter; motion
translation, observations, and teardown continue to use the original class.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

import numpy as np

from cloudrobo_r2c.robots.ur5e.ur5e_adapter import UR5eHardwareAdapter as _OriginalUR5eHardwareAdapter
from cloudrobo_r2c.robots.ur5e.rtde_robot_admit import RTDEUR5eController
from cloudrobo_r2c.robots.ur5e.dh_gripper_admit import DHGripper
from cloudrobo_r2c.robots.ur5e.realsense_camera import RealSenseCamera

logger = logging.getLogger(__name__)


@dataclass
class UR5eHardwareAdapter(_OriginalUR5eHardwareAdapter):
    def connect(self) -> None:
        if self._connected:
            logger.debug("UR5e adapter already connected; skipping.")
            return

        self._action_mode = (
            str(self.config.get("action_mode", "absolute")).strip().lower()
        )
        if self._action_mode not in ("absolute", "delta"):
            raise ValueError(
                f"action_mode must be 'absolute' or 'delta', got: {self._action_mode!r}"
            )
        logger.info("UR5e action_mode: %s", self._action_mode)

        robot_cfg = self._robot_cfg
        if bool(robot_cfg.get("use_external_urcap", False)):
            logger.info(
                "UR5e RTDE mode: External Control URCap (port %s); "
                "the pendant program must be running.",
                robot_cfg.get("ur_cap_port", 50002),
            )
        else:
            logger.info(
                "UR5e RTDE mode: uploaded control script; "
                "the pendant must be in Remote Control mode."
            )
        gripper_cfg = self._gripper_cfg
        cameras_cfg = self._cameras_cfg

        # 1. Robot
        init_joints = None
        if "init_joints" in robot_cfg:
            init_joints = np.array(robot_cfg["init_joints"], dtype=np.float64)

        self._robot = RTDEUR5eController(
            robot_ip=str(robot_cfg["robot_ip"]),
            frequency=int(robot_cfg.get("frequency", 500)),
            lookahead_time=float(robot_cfg.get("lookahead_time", 0.1)),
            gain=int(robot_cfg.get("gain", 300)),
            max_pos_speed=float(robot_cfg.get("max_pos_speed", 0.25)),
            max_rot_speed=float(robot_cfg.get("max_rot_speed", 0.6)),
            tcp_offset=float(robot_cfg.get("tcp_offset", 0.21)),
            init_joints=init_joints,
            verbose=bool(robot_cfg.get("verbose", True)),
            use_external_urcap=bool(robot_cfg.get("use_external_urcap", False)),
            ur_cap_port=int(robot_cfg.get("ur_cap_port", 50002)),
        )
        logger.info("Connecting to UR5e at %s ...", robot_cfg["robot_ip"])
        try:
            self._robot.connect()
            self._ensure_robot_healthy()
            logger.info("UR5e connected.")

            init_state = self._robot.get_state()
            if init_state and "eef_pose" in init_state:
                self._commanded_eef_pose = np.asarray(
                    init_state["eef_pose"], dtype=np.float64
                )
                logger.info("Initial eef_pose: %s", self._commanded_eef_pose)

            # 2. Gripper
            if gripper_cfg:
                self._gripper = DHGripper(
                    port=str(gripper_cfg.get("port", "/dev/ttyUSBDH_")),
                    baudrate=int(gripper_cfg.get("baudrate", 115200)),
                    max_width=float(gripper_cfg.get("max_width", 0.08)),
                    max_speed=float(gripper_cfg.get("max_speed", 0.07273)),
                    max_force=float(gripper_cfg.get("max_force", 140.0)),
                )
                logger.info("Connecting DH gripper at %s ...", gripper_cfg.get("port"))
                self._gripper.connect()
                self._gripper.initialize()
                logger.info("DH gripper connected and initialized.")

            # 3. Cameras
            for cam_cfg in cameras_cfg:
                cam = RealSenseCamera(
                    serial=str(cam_cfg.get("serial", "")),
                    width=int(cam_cfg.get("width", 640)),
                    height=int(cam_cfg.get("height", 480)),
                    fps=int(cam_cfg.get("fps", 30)),
                    name=str(cam_cfg["name"]),
                )
                cam.start()
                self._cameras.append(cam)
                self._camera_names.append(cam.name)
            if cameras_cfg:
                logger.info(
                    "Started %d RealSense camera(s): %s",
                    len(self._cameras),
                    self._camera_names,
                )

            self._ensure_robot_healthy()
            self._connected = True
            logger.info("UR5eHardwareAdapter connected.")
        except Exception:
            # Do not leave a live RTDE thread, gripper, or camera behind when
            # a peripheral (especially the Kunwei sensor in the admit
            # adapter) fails after the robot has connected.
            self.disconnect()
            raise

    def move_to(
        self,
        *,
        pose_euler: Optional[Sequence[float]] = None,
        pose_quat: Optional[Sequence[float]] = None,
        joints: Optional[Sequence[float]] = None,
    ) -> None:
        if self._robot is not None:
            self._ensure_robot_healthy()
        super().move_to(pose_euler=pose_euler, pose_quat=pose_quat, joints=joints)

    def get_observation(self) -> Mapping[str, Any]:
        self._ensure_robot_healthy()
        return super().get_observation()

    def send_action(self, command: Mapping[str, Any]) -> None:
        self._ensure_robot_healthy()
        super().send_action(command)

    def _ensure_robot_healthy(self) -> None:
        robot = self._robot
        if robot is None:
            raise RuntimeError("UR5e RTDE controller is not initialized")
        if robot.is_healthy:
            return
        error = robot.error
        detail = f": {error!r}" if error is not None else ""
        raise RuntimeError(
            f"UR5e RTDE control loop is not healthy{detail}. "
            "Check the preceding RTDE error and robot pendant state."
        )
