"""LingLoong (灵龙-H) R2C hardware adapter — UDP 控制/状态 SDK 接入。

真机链路（LingLoongHardwareAdapter，entry point ``lingloong``）：

- 连接：懒加载 ``linglong_h_sdk``（UDP SDK，以 Python 源码模块交付，
  ``config.sdk_root`` 指向交付根目录，运行时注入 sys.path 后
  ``import linglong_h_sdk``），构造 ``LinglongHSdkClass``（后台状态线程）
  并等待首帧状态 UDP；``mode_manager.enabled: true`` 时经
  ``RobotModeManager`` 上使能 + 摇操模式（阻塞数秒，SDK 时序要求）。
- 观测（get_observation 原始字段，交 ConfigurableDeviceTranslator 映射）：
  ``joint_states``（左臂 7 + 右臂 7 + 腰 4 + 头 2 = 20 关节，
  position/velocity/torque 对应 SDK 状态帧 q/dq/tau）、
  ``end_effector_poses``（左/右臂 + 腰末端，xyzrpy 6 维原样直发）、
  ``end_effector_states``（左右夹爪归一化开度 0~1）、
  ``extensions.chassis``（底盘实际线/角速度 + 电量 0~1 的原始数值列表，
  由映射规则的 extension 块打包为 FLOAT32 × 3 自描述扩展；电量未知的
  NaN 以 -1 上报）。
- 动作（send_action 入参由 r2c_to_device 映射决定，按键动态解析）：
  ``left_joints``/``right_joints``（7）、``waist_joints``（4）、
  ``head_joints``（2）→ 关节目标（mode=0）；``left_eef``/``right_eef``/
  ``waist_eef``（6 维 xyzrpy）→ 末端目标（mode=1）；
  ``left_gripper``/``right_gripper``（0~1）→ 夹爪；
  ``base_vel``（[vx, w]）→ 底盘期望速度（内部保持，显式下发才更新）；
  ``chassis_stop: true`` → 底盘停车。关节组与末端组互斥（SDK 控制帧
  mode=0/1 单选）；未出现的组保留上帧目标（灵龙控制帧为全量字段，
  SDK ``send()`` 每帧整包下发）。``relative: true`` 时各组按叠加
  （增量）解析，默认全量覆盖。
- 键盘/云端命令（register_command）：``go_home``（home_pose 关节复位 +
  底盘停车）、``chassis_stop``、``robot_enable_up`` / ``robot_enable_down``、
  ``robot_normal_mode`` / ``robot_retract_mode``。

软件仿真链路（LingLoongMockAdapter，entry point ``lingloong_mock``）：

- 无 socket、无 SDK：内部维护 mock 控制帧/状态帧（maniSdkCtrl/Sens
  DataClass 同构字段，纯 list），动作目标按 ``max_joint_speed_rad_s`` /
  ``max_tcp_speed_m_s`` 限速平滑逼近、夹爪/底盘速度按速率逼近、电量恒
  0.87。观测与动作走与真机同一上层逻辑，供无硬件 dry-run 联调与 CI 冒烟。

安全：双层 dry_run——``runtime.dry_run``（sync_client 层拦截）与
``hardware.config.dry_run``（本适配器只打印不下发）。真机执行前
两层都必须为 false，人员远离工作空间，急停可随时拍下。
"""

from __future__ import annotations

import json
import logging
import math
import os
import socket
import struct
import threading
import time
import zlib
from typing import Any, Dict, List, Mapping, Optional, Sequence

from cloudrobo_r2c.common.utils import summarize_observation_for_log
from cloudrobo_r2c.core.interfaces import IRobotHardwareAdapter
from cloudrobo_r2c.robots.commands.base import AdapterCommand

logger = logging.getLogger(__name__)

# ── 关节布局（与 linglong_h_sdk 状态帧/控制帧一一对应）────────────────
N_ARM_JOINTS = 7  # 双臂各 7 轴
N_WAIST_JOINTS = 4  # 腰部 4 轴
N_HEAD_JOINTS = 2  # 头部 2 轴
N_JOINTS = 2 * N_ARM_JOINTS + N_WAIST_JOINTS + N_HEAD_JOINTS  # 20
N_GRIPPERS = 2  # 左右夹爪
N_EEF_POSE = 6  # 末端位姿 xyzrpy（原样直发，不做四元数转换）
N_EEF_POSE7 = 7  # 末端位姿 xyz + 四元数（x,y,z,qx,qy,qz,qw）

# 关节名（joint_states.names；与 SDK 状态帧拼接顺序一致）
LINGLOONG_JOINT_NAMES: List[str] = (
    [f"left_arm_j{i + 1}" for i in range(N_ARM_JOINTS)]
    + [f"right_arm_j{i + 1}" for i in range(N_ARM_JOINTS)]
    + [f"waist_j{i + 1}" for i in range(N_WAIST_JOINTS)]
    + [f"head_j{i + 1}" for i in range(N_HEAD_JOINTS)]
)
LEFT_ARM_JOINT_NAMES = LINGLOONG_JOINT_NAMES[:N_ARM_JOINTS]
RIGHT_ARM_JOINT_NAMES = LINGLOONG_JOINT_NAMES[N_ARM_JOINTS : 2 * N_ARM_JOINTS]
WAIST_JOINT_NAMES = LINGLOONG_JOINT_NAMES[2 * N_ARM_JOINTS : 2 * N_ARM_JOINTS + N_WAIST_JOINTS]
HEAD_JOINT_NAMES = LINGLOONG_JOINT_NAMES[2 * N_ARM_JOINTS + N_WAIST_JOINTS :]
GRIPPER_NAMES = ["left_gripper", "right_gripper"]
EEF_POSE_NAMES = ["left_ee", "right_ee", "waist_ee"]  # 观测 end_effector_poses 顺序
# 左右臂的 xyz+四元数（7 维）位姿，与上面的 6 维 xyzrpy 并存；动作可分时控制。
EEF_QUAT_NAMES = ["left_ee_quat", "right_ee_quat"]

# send_action 动作键（r2c_to_device 的 target 名，云端下发映射的键）
ACTION_JOINT_KEYS: Dict[str, int] = {
    "left_joints": N_ARM_JOINTS,
    "right_joints": N_ARM_JOINTS,
    "waist_joints": N_WAIST_JOINTS,
    "head_joints": N_HEAD_JOINTS,
}
ACTION_EEF_KEYS = ("left_eef", "right_eef", "waist_eef")  # 6 维 xyzrpy
# 左右臂 xyz+四元数（7 维）末端位姿目标；与 ACTION_EEF_KEYS 可分时控制，
# 但同一动作里不能同时出现（send_action 校验）。
ACTION_EEF_QUAT_KEYS = ("left_eef_quat", "right_eef_quat")
ACTION_GRIPPER_KEYS = ("left_gripper", "right_gripper")  # 0~1 归一化开度
ACTION_BASE_VEL_KEY = "base_vel"  # [vx, w]
ACTION_CHASSIS_STOP_KEY = "chassis_stop"  # true → 底盘停车
# 遥操会话命令字段（teleop_to_device 映射的 command）：只用于会话门控，
# 不驱动硬件；send_action 会剥离后再下发。
ACTION_TELEOP_COMMAND_KEY = "teleop_command"
# 站点导航字段（r2c_to_device 从 action.extensions 映射）：
#   nav_goal     单站站点名（如 LM1）
#   nav_route    多点路线 JSON 数组字符串
#   nav_goal_id  云端生成的导航请求 id（不是 timestamp）
#   nav_command  cancel / pause / resume，必须搭配 nav_goal_id
ACTION_NAV_GOAL_KEY = "nav_goal"
ACTION_NAV_ROUTE_KEY = "nav_route"
ACTION_NAV_GOAL_ID_KEY = "nav_goal_id"
ACTION_NAV_COMMAND_KEY = "nav_command"
ACTION_NAV_KEYS = {
    ACTION_NAV_GOAL_KEY,
    ACTION_NAV_ROUTE_KEY,
    ACTION_NAV_GOAL_ID_KEY,
    ACTION_NAV_COMMAND_KEY,
}
ACTION_KNOWN_KEYS = (
    set(ACTION_JOINT_KEYS)
    | set(ACTION_EEF_KEYS)
    | set(ACTION_EEF_QUAT_KEYS)
    | set(ACTION_GRIPPER_KEYS)
    | {ACTION_BASE_VEL_KEY, ACTION_CHASSIS_STOP_KEY, ACTION_TELEOP_COMMAND_KEY}
    | ACTION_NAV_KEYS
)

# mode：0=关节模式，1=末端模式（maniSdkCtrlDataClass.mode）
_MODE_JOINT = 0
_MODE_EEF = 1

_HOME_POSE: List[float] = [0.0] * N_JOINTS


def _as_float_list(value: Any, name: str, expect: Optional[int] = None) -> List[float]:
    """把任意序列转成 float 列表；expect 给定时校验长度。"""
    if isinstance(value, (str, bytes)):
        raise ValueError(f"action field {name!r} must be a numeric sequence")
    try:
        out = [float(v) for v in value]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"action field {name!r} must be numeric: {exc}") from exc
    if expect is not None and len(out) != expect:
        raise ValueError(f"action field {name!r} needs {expect} values, got {len(out)}")
    return out


def _pose7_to_xyzrpy(pose: Sequence[float]) -> List[float]:
    """[x,y,z,qx,qy,qz,qw] → [x,y,z,roll,pitch,yaw]（ZYX 内旋欧拉角，弧度）。

    VR 遥操（teleop.proto）位姿为四元数 7 维；灵龙控制帧要求 xyzrpy 6 维。
    四元数按 (x,y,z,w) 顺序读取并归一化后转欧拉角。
    """
    x, y, z, qx, qy, qz, qw = (float(v) for v in pose[:7])
    norm = math.sqrt(qx * qx + qy * qy + qz * qz + qw * qw) or 1.0
    qx, qy, qz, qw = qx / norm, qy / norm, qz / norm, qw / norm
    roll = math.atan2(2.0 * (qw * qx + qy * qz), 1.0 - 2.0 * (qx * qx + qy * qy))
    sinp = 2.0 * (qw * qy - qz * qx)
    pitch = math.copysign(math.pi / 2.0, sinp) if abs(sinp) >= 1.0 else math.asin(sinp)
    yaw = math.atan2(2.0 * (qw * qz + qx * qy), 1.0 - 2.0 * (qy * qy + qz * qz))
    return [x, y, z, roll, pitch, yaw]


def _eef_pose6(values: Any, key: str) -> List[float]:
    """末端位姿归一化为 6 维 xyzrpy（接受 6 维 xyzrpy 或 7 维四元数）。"""
    pose = _as_float_list(values, key)
    if len(pose) == 7:
        return _pose7_to_xyzrpy(pose)
    if len(pose) != N_EEF_POSE:
        raise ValueError(f"action field {key!r} needs {N_EEF_POSE} or 7 values, got {len(pose)}")
    return pose


def _xyzrpy_to_pose7(pose: Sequence[float]) -> List[float]:
    """[x,y,z,roll,pitch,yaw] → [x,y,z,qx,qy,qz,qw]（ZYX 内旋，弧度）。

    ``_pose7_to_xyzrpy`` 的逆变换，用于把 SDK 的 xyzrpy 观测同时上报成
    xyz+四元数位姿。
    """
    x, y, z, roll, pitch, yaw = (float(v) for v in pose[:N_EEF_POSE])
    cr, sr = math.cos(roll / 2.0), math.sin(roll / 2.0)
    cp, sp = math.cos(pitch / 2.0), math.sin(pitch / 2.0)
    cy, sy = math.cos(yaw / 2.0), math.sin(yaw / 2.0)
    qw = cr * cp * cy + sr * sp * sy
    qx = sr * cp * cy - cr * sp * sy
    qy = cr * sp * cy + sr * cp * sy
    qz = cr * cp * sy - sr * sp * cy
    return [x, y, z, qx, qy, qz, qw]


def _eef_pose7(values: Any, key: str) -> List[float]:
    """末端位姿归一化为 7 维 xyz+四元数（只接受 7 维 x,y,z,qx,qy,qz,qw）。"""
    pose = _as_float_list(values, key)
    if len(pose) != N_EEF_POSE7:
        raise ValueError(
            f"action field {key!r} needs {N_EEF_POSE7} values (x,y,z,qx,qy,qz,qw), got {len(pose)}"
        )
    norm = math.sqrt(sum(v * v for v in pose[3:7])) or 1.0
    return pose[:3] + [v / norm for v in pose[3:7]]


def _load_lingloong_sdk(sdk_root: str) -> Any:
    """懒加载灵龙 SDK（sys.path 注入 sdk_root 后 import linglong_h_sdk）。"""
    import sys

    sdk_root = os.path.abspath(os.path.expanduser(str(sdk_root)))
    if not os.path.isdir(sdk_root):
        raise FileNotFoundError(f"sdk_root does not exist: {sdk_root!r}")
    if sdk_root not in sys.path:
        sys.path.insert(0, sdk_root)
    try:
        import linglong_h_sdk  # noqa: PLC0415  (vendor SDK, lazy import)
    except ImportError as exc:  # pragma: no cover - 环境缺依赖
        raise ImportError(
            "cannot import linglong_h_sdk; check sdk_root and its requirements (numpy, PyYAML)"
        ) from exc
    return linglong_h_sdk


class _ChassisStopCommand(AdapterCommand):
    """底盘停车：base_vel 目标清零并立即下发保持帧。"""

    requires_pause = False

    def execute(self, **kwargs: Any) -> None:
        self.adapter.stop_chassis()


class _GoHomeCommand(AdapterCommand):
    """go_home：全部关节回 home_pose（阻塞 ~home_send_s 秒发送保持帧）。"""

    requires_pause = False

    def execute(self, **kwargs: Any) -> None:
        self.adapter.go_home()


class _RobotModeCommand(AdapterCommand):
    """灵龙模式包命令：enable_up/down、normal/retract（阻塞数秒）。"""

    requires_pause = False

    def __init__(self, adapter: Any, config: dict) -> None:
        super().__init__(adapter, config)
        self._action = str(config.get("action", ""))

    def execute(self, **kwargs: Any) -> None:
        self.adapter.send_robot_mode_command(self._action)


class _MockCtrl:
    """灵龙 mock 控制帧（字段与 maniSdkCtrlDataClass 对应；纯 list，无 SDK 依赖）。"""

    def __init__(self) -> None:
        self.mode = _MODE_JOINT
        self.arm_q_exp_l = [0.0] * N_ARM_JOINTS
        self.arm_q_exp_r = [0.0] * N_ARM_JOINTS
        self.waist_q_exp = [0.0] * N_WAIST_JOINTS
        self.head_q_exp = [0.0] * N_HEAD_JOINTS
        # 末端期望初值取 SDK maniSdkCtrlDataClass 同款默认位
        self.arm_pos_exp_l = [0.3, 0.25, 0.65]
        self.arm_att_exp_l = [0.0, 0.0, 0.0]
        self.arm_pos_exp_r = [0.3, -0.25, 0.65]
        self.arm_att_exp_r = [0.0, 0.0, 0.0]
        self.waist_pos_exp = [0.0, 0.0, 0.8]
        self.waist_att_exp = [0.0, 0.0, 0.0]
        self.cap_l = 0.0
        self.cap_r = 0.0


class _MockState:
    """灵龙 mock 状态帧（字段与 maniSdkSensDataClass 同构；纯 list）。"""

    def __init__(self) -> None:
        self.q = [[0.0] * N_ARM_JOINTS, [0.0] * N_ARM_JOINTS]
        self.dq = [[0.0] * N_ARM_JOINTS, [0.0] * N_ARM_JOINTS]
        self.tau = [[0.0] * N_ARM_JOINTS, [0.0] * N_ARM_JOINTS]
        self.epos_h = [[0.0] * (N_EEF_POSE + 1), [0.0] * (N_EEF_POSE + 1)]
        self.epos_waist = [0.0] * (N_EEF_POSE + 1)
        self.cap_rate = [0.0, 0.0]
        self.waist = [0.0] * N_WAIST_JOINTS
        self.head = [0.0] * N_HEAD_JOINTS
        self.base_vel = [0.0, 0.0]
        self.battery_level = 0.87


class LingLoongHardwareAdapter(IRobotHardwareAdapter):
    """灵龙-H 真机适配器（entry point ``lingloong``）。

    config（hardware.config）字段::

        sdk_root: "..."        # linglong_h_sdk 交付根目录（其下有 linglong_h_sdk/）
        ip: "192.168.1.28"     # 本体控制/状态 UDP
        cmd_port: 3336
        state_port: 3333
        chassis:               # 底盘（TCP 速度命令 + 状态查询）
          enabled: true        # false=固定底盘：速度目标恒置零、不连 TCP
          ip: "192.168.1.204"
          cmd_port: 19205
          state_port: 19204
          tcp_on_send: true    # SDK send() 是否联动底盘 TCP 速度命令
        mode_manager:          # 使能/模式包（UDP 4141）
          enabled: true
          port: 4141
          enable_on_connect: true     # connect 时自动上使能 + 摇操模式
        state_timeout_s: 2.0   # 首帧状态 UDP 等待
        auto_state_thread: true
        dry_run: false         # 硬件层 dry_run：动作只打印不下发
        relative: false        # true 时动作组按叠加（增量）解析
        home_pose: [...]       # go_home 目标（20 关节，弧度）
        home_send_s: 2.0       # go_home 保持帧时长
        mock:                  # 仅 mock 变体读取（见 LingLoongMockAdapter）
    """

    # 仿真面开关（类属性）：真机 False；LingLoongMockAdapter 置 True。
    mock_enabled = False

    def __init__(
        self,
        config: Mapping[str, Any],
        _config_dir: str = "",
    ) -> None:
        cfg = dict(config or {})
        self._cfg = cfg
        # RobotFactory 注入的配置目录（robot config 所在目录）；相对
        # sdk_root 相对它解析
        self._config_dir = str(_config_dir or "")
        self._dry_run = bool(cfg.get("dry_run", False))
        self._relative = bool(cfg.get("relative", False))
        self._sdk: Optional[Any] = None  # linglong_h_sdk 模块（真机）
        self._robot: Optional[Any] = None  # LinglongHSdkClass 实例（真机）
        self._mode_mgr: Optional[Any] = None  # RobotModeManager 实例（真机）
        self._connected = False
        self._last_observation: Dict[str, Any] = {}
        # 相机帧源（ICameraFrameSource：LCAM UDP 拉流）——cameras.enabled 时
        # 在 connect 中懒创建；帧槽供 camera_manager 推流读取
        self._camera_client: Optional[Any] = None
        self._camera_id_map: Dict[str, int] = {}
        self._camera_last_ts: Dict[str, float] = {}
        # 深度接收（ROS2 深度桥 → 本地 UDP；16UC1 zlib 分片协议 "DPTH"）
        self._depth_sock: Optional[socket.socket] = None
        self._depth_thread: Optional[threading.Thread] = None
        self._depth_stop = threading.Event()
        self._latest_depth: Optional[Any] = None
        self._depth_parts: Dict[int, Any] = {}
        self._send_lock = threading.Lock()
        # 站点导航（SEER 原厂 3051/3066/1100）：与灵龙 SDK 动作链路解耦，
        # 独立线程；mock 变体不启动导航。
        nav_cfg = dict(cfg.get("nav", {}) or {})
        self._nav_enabled = bool(nav_cfg.get("enabled", False)) and not self.mock_enabled
        self._nav: Optional[Any] = None
        if self._nav_enabled:
            try:
                from .seer_nav import SeerNavClient
            except ImportError:  # pragma: no cover - direct script/local test
                from seer_nav import SeerNavClient  # type: ignore

            self._nav = SeerNavClient(nav_cfg)

        home = cfg.get("home_pose")
        if home is not None:
            home = _as_float_list(home, "home_pose", N_JOINTS)
        else:
            home = list(_HOME_POSE)
        self._home_pose = home
        self._home_send_s = max(0.0, float(cfg.get("home_send_s", 2.0)))

        chassis_cfg = dict(cfg.get("chassis", {}) or {})
        self._chassis_enabled = bool(chassis_cfg.get("enabled", True))
        self._chassis_vel: List[float] = [0.0, 0.0]  # base_vel 目标（保持）

        if self.mock_enabled:
            self._mock_ctrl = _MockCtrl()
            self._mock_state = _MockState()
            mock_cfg = dict(cfg.get("mock", {}) or {})
            self._mock_joint_speed = max(1e-3, float(mock_cfg.get("max_joint_speed_rad_s", 1.5)))
            self._mock_tcp_speed = max(1e-3, float(mock_cfg.get("max_tcp_speed_m_s", 0.25)))
            self._mock_last_step = time.monotonic()
        else:
            self._mock_ctrl = None
            self._mock_state = None
            self._mock_joint_speed = 0.0
            self._mock_tcp_speed = 0.0
            self._mock_last_step = 0.0

        # 命令在 __init__ 注册（sync_client 启动时的 keymap 校验先于 connect()）
        self.register_command("chassis_stop", _ChassisStopCommand(self, {}))
        self.register_command("go_home", _GoHomeCommand(self, {}))
        for name, action in (
            ("robot_enable_up", "enable_up"),
            ("robot_enable_down", "enable_down"),
            ("robot_normal_mode", "normal"),
            ("robot_retract_mode", "retract"),
        ):
            self.register_command(name, _RobotModeCommand(self, {"action": action}))

    # ── 内部：模式管理（真机）────────────────────────────────────────

    def _ensure_mode_manager(self) -> None:
        if self._mode_mgr is not None:
            return
        mode_cfg = dict(self._cfg.get("mode_manager", {}) or {})
        if not bool(mode_cfg.get("enabled", True)):
            return
        sdk = self._sdk
        self._mode_mgr = sdk.RobotModeManager(
            ip=str(self._cfg.get("ip", sdk.DEFAULT_ROBOT_IP)),
            port=int(mode_cfg.get("port", sdk.DEFAULT_MODE_PORT)),
            debug=bool(mode_cfg.get("debug", False)),
        )

    def _enable_and_enter_operation(self) -> None:
        """connect 时自动上使能 + 进入工作模式（RobotModeManager 时序阻塞）。

        工作模式由 ``mode_manager.mode`` 决定（默认 ``autonomous``）：
        - ``autonomous``（默认）：上使能 + 自主模式（inference_teleop_mode=1），
          云端推理/遥操动作可执行；
        - ``operation``：上使能 + 摇操模式（inference_teleop_mode=0）。
        """
        if self._mode_mgr is None:
            return
        mode_cfg = dict(self._cfg.get("mode_manager", {}) or {})
        if not bool(mode_cfg.get("enable_on_connect", True)):
            return
        mode = str(mode_cfg.get("mode", "autonomous") or "autonomous").lower()
        logger.info("lingloong mode manager: enable_up + %s mode ...", mode)
        self._mode_mgr.robot_enable_up()
        if mode == "operation":
            self._mode_mgr.robot_operation_mode()
        else:
            self._mode_mgr.robot_autonomous_mode()
        logger.info("lingloong mode manager: enabled (%s mode)", mode)

    # ── lifecycle ────────────────────────────────────────────────────

    def connect(self) -> None:
        if self._connected:
            logger.debug("lingloong adapter already connected")
            return
        if self._dry_run:
            logger.warning(
                "hardware dry_run is ENABLED: actions will be logged, never sent to the robot"
            )
        if self.mock_enabled:
            logger.info("lingloong MOCK adapter: in-process simulation (no SDK/socket)")
            self._connected = True
            return

        sdk_cfg = self._cfg.get("sdk_root") or os.environ.get("LINGLOONG_SDK_ROOT")
        if not sdk_cfg:
            raise ValueError(
                "lingloong adapter requires hardware.config.sdk_root or the LINGLOONG_SDK_ROOT environment variable "
                "(the delivery root that contains linglong_h_sdk/)"
            )
        sdk_root = str(sdk_cfg)
        if not os.path.isabs(sdk_root) and self._config_dir:
            sdk_root = os.path.join(self._config_dir, sdk_root)
        self._sdk = _load_lingloong_sdk(sdk_root)
        chassis_cfg = dict(self._cfg.get("chassis", {}) or {})
        robot = self._sdk.LinglongHSdkClass(
            ip=str(self._cfg.get("ip", self._sdk.DEFAULT_ROBOT_IP)),
            port=int(self._cfg.get("cmd_port", self._sdk.DEFAULT_CMD_PORT)),
            state_port=int(self._cfg.get("state_port", self._sdk.DEFAULT_STATE_PORT)),
            chassis_tcp_on_send=(
                self._chassis_enabled and bool(chassis_cfg.get("tcp_on_send", True))
            ),
            auto_state_thread=bool(self._cfg.get("auto_state_thread", True)),
            debug=bool(self._cfg.get("debug", False)),
        )
        robot.configure_chassis_tcp(
            ip=str(chassis_cfg.get("ip", self._sdk.DEFAULT_CHASSIS_IP)),
            port=int(chassis_cfg.get("cmd_port", self._sdk.DEFAULT_CHASSIS_CMD_PORT)),
            timeout_s=float(chassis_cfg.get("timeout_s", 0.2)),
        )
        robot.configure_chassis_state_tcp(
            ip=str(chassis_cfg.get("ip", self._sdk.DEFAULT_CHASSIS_IP)),
            # 部分 SDK 交付版本未导出该常量（sdk_base 定义但 __init__ 未 re-export）
            port=int(
                chassis_cfg.get(
                    "state_port",
                    getattr(self._sdk, "DEFAULT_CHASSIS_STATE_PORT", 19204),
                )
            ),
        )
        try:
            ok = robot.wait_for_first_state_udp(
                total_timeout_s=float(self._cfg.get("state_timeout_s", 2.0))
            )
            if not ok:
                logger.warning(
                    "lingloong state UDP not received within timeout; "
                    "observations may be zeros until the robot replies"
                )
            self._robot = robot
            self._ensure_mode_manager()
            self._enable_and_enter_operation()
            self._ensure_camera_client()
            if self._nav is not None:
                self._nav.start()
            self._ensure_depth_receiver()
        except Exception:
            # 连接半途失败：按 disconnect 的顺序释放已获取的资源（robot/导航/相机/深度/模式管理），
            # 保证资源申请与释放在异常路径上同样成对。
            robot, self._robot = self._robot, None
            if self._nav is not None:
                try:
                    self._nav.stop()
                except Exception:
                    logger.warning(
                        "seer navigation stop failed during connect cleanup", exc_info=True
                    )
            self._stop_depth_receiver()
            self._stop_camera_client()
            mgr, self._mode_mgr = self._mode_mgr, None
            if mgr is not None:
                try:
                    mgr.close()
                except Exception:
                    logger.warning(
                        "mode manager close failed during connect cleanup", exc_info=True
                    )
            if robot is not None:
                try:
                    robot.close()
                except Exception:
                    logger.warning(
                        "lingloong robot close failed during connect cleanup", exc_info=True
                    )
            raise
        self._connected = True
        logger.info("lingloong robot connected (ctrl=%s)", robot.peer())

    def disconnect(self) -> None:
        if self._nav is not None:
            try:
                self._nav.stop()
            except Exception:
                logger.warning("seer navigation stop failed", exc_info=True)
        robot, self._robot = self._robot, None
        self._stop_depth_receiver()
        self._stop_camera_client()
        if robot is not None:
            try:
                # 断开前底盘停车（最后一次 send 联动底盘 TCP）
                robot.set_base_vel(0.0, 0.0)
                robot.send()
            except Exception:
                logger.warning("lingloong chassis stop on disconnect failed", exc_info=True)
            try:
                robot.close()
            except Exception:
                logger.warning("lingloong robot close failed", exc_info=True)
        mgr, self._mode_mgr = self._mode_mgr, None
        if mgr is not None:
            try:
                mgr.close()
            except Exception:
                logger.warning("mode manager close failed on disconnect", exc_info=True)
        if self._connected or self.mock_enabled:
            logger.info("lingloong adapter disconnected (mock=%s)", self.mock_enabled)
        self._connected = False

    # ── 观测 ─────────────────────────────────────────────────────────

    def _build_observation(
        self, sens: Any, images: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        eef_left = [float(v) for v in sens.epos_h[0][:N_EEF_POSE]]
        eef_right = [float(v) for v in sens.epos_h[1][:N_EEF_POSE]]
        eef_waist = [float(v) for v in sens.epos_waist[:N_EEF_POSE]]
        chassis_vel = [float(sens.base_vel[0]), float(sens.base_vel[1])]
        battery = float(sens.battery_level)
        # NaN 电量（底盘链路未回包）置 -1，避免 FLOAT32 扩展打包失败
        if math.isnan(battery):
            battery = -1.0
        obs: Dict[str, Any] = {
            "joint_states": {
                "names": list(LINGLOONG_JOINT_NAMES),
                "position": [
                    float(v)
                    for v in (
                        list(sens.q[0]) + list(sens.q[1]) + list(sens.waist) + list(sens.head)
                    )
                ],
                # 速度/力矩 SDK 仅提供双臂；腰/头以 0 填充保持 names 对齐
                "velocity": [float(v) for v in (list(sens.dq[0]) + list(sens.dq[1]))]
                + [0.0] * (N_WAIST_JOINTS + N_HEAD_JOINTS),
                "torque": [float(v) for v in (list(sens.tau[0]) + list(sens.tau[1]))]
                + [0.0] * (N_WAIST_JOINTS + N_HEAD_JOINTS),
            },
            "end_effector_poses": {
                # 6 维 xyzrpy（原字段）+ 左右臂 7 维 xyz+四元数（新增）
                "names": list(EEF_POSE_NAMES) + list(EEF_QUAT_NAMES),
                "pose": [
                    eef_left,
                    eef_right,
                    eef_waist,
                    _xyzrpy_to_pose7(eef_left),
                    _xyzrpy_to_pose7(eef_right),
                ],
            },
            "end_effector_states": {
                "names": list(GRIPPER_NAMES),
                "position": [float(sens.cap_rate[0]), float(sens.cap_rate[1])],
            },
            # 底盘原始数值 [vx, w, battery]：由映射规则的 extension 块
            # （dtype FLOAT32, shape [3]）负责打包为自描述 ExtensionValue
            "extensions": {
                "chassis": [chassis_vel[0], chassis_vel[1], battery],
            },
        }
        if images:
            # 相机帧（BGR ndarray）以**顶层键**并入观测（与 dummy/songyi 一致，
            # device_to_r2c 的 source_path 直接取 "head"/"left"/...）；
            # ndarray_to_jpeg/ndarray_to_png 规则负责编码为 images.color/depth
            obs.update(images)
        return obs

    def _collect_camera_images(self) -> Dict[str, Any]:
        """取三路彩色相机最新帧（无帧的通道跳过，避免阻塞观测）。"""
        client = self._camera_client
        if client is None:
            return {}
        images: Dict[str, Any] = {}
        for name in ("head", "left", "right"):
            try:
                frame = self.get_latest_frame(name)
            except Exception:
                frame = None
            if frame is not None:
                images[name] = frame
        depth = self._latest_depth
        if depth is not None:
            images["depth_head"] = depth
        return images

    def get_observation(self) -> Mapping[str, Any]:
        if self.mock_enabled:
            # mock：观测读取同时推进仿真（状态按限速逼近动作目标）
            self._mock_step()
            sens = self._mock_state
        else:
            robot = self._robot
            if robot is None:
                raise RuntimeError("lingloong adapter is not connected")
            robot.fetch_robot_state()
            sens = robot.sens
        obs = self._build_observation(sens, images=self._collect_camera_images())
        self._last_observation = obs
        return obs

    def get_runtime(self, tick: int = 0) -> Optional[Mapping[str, Any]]:
        """Collector for ``{project_id}/{device_id}/state/current``。

        本地发布频率由绑定 ``rate_hz`` 决定（示例配置 30Hz）；上云频率由
        forwarder 的 ``state/current`` 路由 ``sample_min_interval_s`` 降频
        （0.2 → 5Hz），本地高频 / 云端低频各取其值。

        数据源与观测同源：最近一次 ``get_observation`` 的 joint_states /
        end_effector_poses / end_effector_states 直取，避免状态发布线程与
        推理循环各自重复读 SDK 状态帧；首个观测到来前返回 None（该帧跳过）。
        """
        if self.mock_enabled and not self._last_observation:
            self._mock_step()
        obs = self._last_observation
        if not obs and self._robot is not None:
            sens = self._robot.sens
            obs = self._build_observation(sens)
        if not obs:
            return None
        joint = obs.get("joint_states") or {}
        ee_poses = obs.get("end_effector_poses") or {}
        ee_states = obs.get("end_effector_states") or {}
        joint_names = list(joint.get("names") or LINGLOONG_JOINT_NAMES)
        pose_names = list(ee_poses.get("names") or [])
        state_names = list(ee_states.get("names") or [])
        return {
            "timestamp": int(time.time() * 1000),
            # 静态地理位置（hardware.config.location，缺省空串）；
            # 无朝向推算（灵龙无腰部旋转语义），第一段恒 0
            "location": str(self._cfg.get("location", "")),
            "joint_states": {
                "type": [f"J{i + 1}" for i in range(len(joint_names))],
                "names": joint_names,
                # current_state 云端约定关节角/角速度为「度」（deg、deg/s）；
                # 观测（observation）仍按 SDK 原生弧度上报，两者不混用
                "position": [math.degrees(float(v)) for v in (joint.get("position") or [])],
                "velocity": [math.degrees(float(v)) for v in (joint.get("velocity") or [])],
                "torque": [float(v) for v in (joint.get("torque") or [])],
            },
            "end_effector_poses": {
                "type": [f"EE{i + 1}" for i in range(len(pose_names))],
                "names": pose_names,
                "pose": [[float(v) for v in p] for p in (ee_poses.get("pose") or [])],
            },
            "end_effector_states": {
                "type": [f"EE{i + 1}" for i in range(len(state_names))],
                "names": state_names,
                "position": [float(v) for v in (ee_states.get("position") or [])],
            },
        }

    # ── 导航状态（state/navigation_states collector）─────────────────

    def get_navigation_state(self, tick: int = 0) -> Optional[Mapping[str, Any]]:
        """Collector for ``{project_id}/{device_id}/state/navigation_states``.

        Returns None until the SEER client has produced its first status, so
        the topic runtime can skip the frame.
        """
        if self._nav is None:
            return None
        state = self._nav.get_navigation_state()
        return state or None

    # ── 相机帧源（ICameraFrameSource：LCAM UDP pull）──────────────────
    # SDK CameraUdpPullClient 后台线程按 poll_hz 向相机 bridge 发 REQUEST，
    # 缓存 head(0)/left(1)/right(2) 三路 JPEG。帧槽供 camera_manager 推流读取；
    # cameras.enabled=false（缺省）时不创建客户端、camera_streaming 自动不可用。

    CAMERA_DEFAULT_IDS: Dict[str, int] = {"head": 0, "left": 1, "right": 2}

    def _ensure_camera_client(self) -> None:
        if self._camera_client is not None or self.mock_enabled:
            return
        cam_cfg = dict(self._cfg.get("cameras", {}) or {})
        if not bool(cam_cfg.get("enabled", False)):
            return
        cid_map = dict(cam_cfg.get("camera_ids") or self.CAMERA_DEFAULT_IDS)
        self._camera_id_map = {str(k): int(v) for k, v in cid_map.items()}
        host = str(cam_cfg.get("host") or self._cfg.get("ip", ""))
        port = int(cam_cfg.get("port", 16001))
        self._camera_client = self._sdk.CameraUdpPullClient(
            robot_host=host,
            robot_port=port,
            poll_hz=float(cam_cfg.get("poll_hz", 30.0)),
        )
        logger.info(
            "lingloong camera UDP pull started (host=%s port=%s ids=%s)",
            host,
            port,
            self._camera_id_map,
        )

    def _stop_camera_client(self) -> None:
        client, self._camera_client = self._camera_client, None
        if client is not None:
            try:
                client.stop()
            except Exception:
                logger.warning("lingloong camera client stop failed", exc_info=True)

    # ── 深度接收（ROS2 深度桥 → 本地 UDP）──────────────────────────
    # 协议：magic "DPTH" + seq(u32) + idx(u16) + cnt(u16) + h(u16) + w(u16)
    #       + stamp_ns(u64) + zlib(raw uint16 深度图分片)
    _DEPTH_HDR = struct.Struct("!4sI H H H H Q")

    def _ensure_depth_receiver(self) -> None:
        if self._depth_sock is not None or self.mock_enabled:
            return
        depth_cfg = dict(self._cfg.get("depth", {}) or {})
        if not bool(depth_cfg.get("enabled", False)):
            return
        port = int(depth_cfg.get("port", 16002))
        # 默认只接收本机深度桥（127.0.0.1）；跨机部署时用 depth.bind=0.0.0.0 显式放开。
        bind_addr = str(depth_cfg.get("bind", "127.0.0.1") or "127.0.0.1")
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
            sock.bind((bind_addr, port))
            sock.settimeout(0.5)
            self._depth_sock = sock
            self._depth_stop.clear()
            self._depth_thread = threading.Thread(
                target=self._depth_loop, name="lingloong-depth", daemon=True
            )
            self._depth_thread.start()
        except Exception:
            # 申请阶段失败：立即释放 socket，与 _stop_depth_receiver 成对
            self._depth_sock = None
            sock.close()
            raise
        logger.info("lingloong depth receiver started (udp :%d)", port)

    def _stop_depth_receiver(self) -> None:
        self._depth_stop.set()
        thread, self._depth_thread = self._depth_thread, None
        if thread is not None:
            thread.join(timeout=1.5)
        sock, self._depth_sock = self._depth_sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                logger.warning("lingloong depth socket close failed", exc_info=True)
        self._depth_parts.clear()

    def _depth_loop(self) -> None:
        hdr = self._DEPTH_HDR
        while not self._depth_stop.is_set():
            sock = self._depth_sock
            if sock is None:
                return
            try:
                pkt, _ = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            if len(pkt) <= hdr.size:
                continue
            magic, seq, idx, cnt, h, w, _stamp = hdr.unpack_from(pkt)
            if magic != b"DPTH" or cnt == 0 or idx >= cnt:
                continue
            ent = self._depth_parts.get(seq)
            if ent is None or ent["cnt"] != cnt:
                ent = {"cnt": cnt, "parts": [None] * cnt, "h": h, "w": w}
                self._depth_parts[seq] = ent
            ent["parts"][idx] = pkt[hdr.size :]
            if any(p is None for p in ent["parts"]):
                continue
            try:
                import numpy as np  # noqa: PLC0415

                raw = zlib.decompress(b"".join(ent["parts"]))
                self._latest_depth = np.frombuffer(raw, dtype=np.uint16)[: h * w].reshape(h, w)
            except Exception:
                logger.warning("depth frame decode failed", exc_info=True)
            self._depth_parts.pop(seq, None)
            if len(self._depth_parts) > 2:
                for key in sorted(self._depth_parts)[:-2]:
                    self._depth_parts.pop(key, None)

    def get_latest_frame(self, camera_id: str) -> Optional[Any]:
        """ICameraFrameSource：最新 BGR 帧（numpy ndarray）；无有效帧返回 None。"""
        client = self._camera_client
        if client is None:
            return None
        sdk_id = self._camera_id_map.get(str(camera_id))
        if sdk_id is None:
            return None
        frame = client.get_frame(sdk_id)
        if not frame.valid or not frame.jpg_bytes:
            return None
        try:
            import cv2
            import numpy as np
        except ImportError:  # pragma: no cover - 环境缺 opencv
            logger.warning("lingloong camera needs opencv-python-headless")
            return None
        arr = cv2.imdecode(np.frombuffer(frame.jpg_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
        if arr is None:
            return None
        self._camera_last_ts[str(camera_id)] = time.monotonic()
        return arr

    def get_latest_timestamp(self, camera_id: str) -> float:
        """ICameraFrameSource：与最近一帧对应的 monotonic 时间戳（秒）。"""
        return float(self._camera_last_ts.get(str(camera_id), 0.0))

    # ── 动作（真机：写入 SDK 控制帧后 send）─────────────────────────

    def _apply_joint_action(self, key: str, values: Any) -> None:
        q = _as_float_list(values, key, ACTION_JOINT_KEYS[key])
        robot = self._robot
        if key == "left_joints":
            robot.set_left_arm_joint(q, relative=self._relative)
        elif key == "right_joints":
            robot.set_right_arm_joint(q, relative=self._relative)
        elif key == "waist_joints":
            robot.set_waist_joint(q, relative=self._relative)
        else:
            robot.set_head_joint(q, sync_att=True, relative=self._relative)

    def _apply_eef_action(self, key: str, values: Any) -> None:
        pose = _eef_pose6(values, key)
        pos, rpy = pose[:3], pose[3:6]
        robot = self._robot
        if key == "left_eef":
            robot.set_left_end(pos, rpy, relative=self._relative)
        elif key == "right_eef":
            robot.set_right_end(pos, rpy, relative=self._relative)
        else:
            robot.set_waist_end(pos, rpy, relative=self._relative)

    def _apply_eef_quat_action(self, key: str, values: Any) -> None:
        """7 维 xyz+四元数目标 → SDK 的 xyzrpy 末端目标。"""
        pose = _eef_pose7(values, key)
        xyzrpy = _pose7_to_xyzrpy(pose)
        robot = self._robot
        if key == "left_eef_quat":
            robot.set_left_end(xyzrpy[:3], xyzrpy[3:6], relative=self._relative)
        else:
            robot.set_right_end(xyzrpy[:3], xyzrpy[3:6], relative=self._relative)

    def _apply_base_vel(self, command: Mapping[str, Any]) -> None:
        if ACTION_BASE_VEL_KEY in command:
            vel = _as_float_list(command[ACTION_BASE_VEL_KEY], ACTION_BASE_VEL_KEY, 2)
        else:
            vel = [0.0, 0.0]
        if not self._chassis_enabled:
            if ACTION_BASE_VEL_KEY in command:
                logger.info("chassis disabled: base_vel %s forced to zero", vel)
            vel = [0.0, 0.0]
        self._chassis_vel = vel
        self._robot.set_base_vel(vel[0], vel[1])

    def _apply_action_to_ctrl(self, command: Mapping[str, Any]) -> None:
        """按动作键写入 SDK 控制帧（不发送）。"""
        robot = self._robot
        has_joint = any(k in command for k in ACTION_JOINT_KEYS)
        has_eef = any(k in command for k in ACTION_EEF_KEYS)
        has_eef_quat = any(k in command for k in ACTION_EEF_QUAT_KEYS)
        if has_eef and has_eef_quat:
            raise ValueError(
                "lingloong action cannot mix 6-DoF xyzrpy and 7-DoF "
                "xyz+quaternion end-effector targets: send one representation "
                "per action"
            )
        if has_joint and (has_eef or has_eef_quat):
            raise ValueError(
                "lingloong action cannot mix joint and end-effector targets: "
                "control frame mode=0/1 is exclusive"
            )
        if has_eef or has_eef_quat:
            robot.set_mode(_MODE_EEF)
        elif has_joint:
            robot.set_mode(_MODE_JOINT)
        for key in ACTION_JOINT_KEYS:
            if key in command:
                self._apply_joint_action(key, command[key])
        for key in ACTION_EEF_KEYS:
            if key in command:
                self._apply_eef_action(key, command[key])
        for key in ACTION_EEF_QUAT_KEYS:
            if key in command:
                self._apply_eef_quat_action(key, command[key])
        if "left_gripper" in command or "right_gripper" in command:
            # set_cap 双侧同帧下发：缺省侧以当前反馈兜底
            sens = robot.sens
            left = command.get("left_gripper", float(sens.cap_rate[0]))
            right = command.get("right_gripper", float(sens.cap_rate[1]))
            robot.set_cap(float(left), float(right))
        if ACTION_CHASSIS_STOP_KEY in command or ACTION_BASE_VEL_KEY in command:
            self._apply_base_vel(command)

    # ── 动作（mock：写入 mock 控制帧，状态限速逼近）─────────────────

    def _mock_send(self, command: Mapping[str, Any]) -> None:
        ctrl = self._mock_ctrl
        has_joint = any(k in command for k in ACTION_JOINT_KEYS)
        has_eef = any(k in command for k in ACTION_EEF_KEYS)
        has_eef_quat = any(k in command for k in ACTION_EEF_QUAT_KEYS)
        if has_eef and has_eef_quat:
            raise ValueError(
                "lingloong action cannot mix 6-DoF xyzrpy and 7-DoF "
                "xyz+quaternion end-effector targets"
            )
        if has_joint and (has_eef or has_eef_quat):
            raise ValueError("lingloong action cannot mix joint and end-effector targets")
        if has_eef or has_eef_quat:
            ctrl.mode = _MODE_EEF
        elif has_joint:
            ctrl.mode = _MODE_JOINT
        if "left_joints" in command:
            ctrl.arm_q_exp_l = _as_float_list(command["left_joints"], "left_joints", N_ARM_JOINTS)
        if "right_joints" in command:
            ctrl.arm_q_exp_r = _as_float_list(command["right_joints"], "right_joints", N_ARM_JOINTS)
        if "waist_joints" in command:
            ctrl.waist_q_exp = _as_float_list(
                command["waist_joints"], "waist_joints", N_WAIST_JOINTS
            )
        if "head_joints" in command:
            ctrl.head_q_exp = _as_float_list(command["head_joints"], "head_joints", N_HEAD_JOINTS)
        if "left_eef" in command:
            pose = _eef_pose6(command["left_eef"], "left_eef")
            ctrl.arm_pos_exp_l, ctrl.arm_att_exp_l = pose[:3], pose[3:6]
        if "right_eef" in command:
            pose = _eef_pose6(command["right_eef"], "right_eef")
            ctrl.arm_pos_exp_r, ctrl.arm_att_exp_r = pose[:3], pose[3:6]
        if "waist_eef" in command:
            pose = _eef_pose6(command["waist_eef"], "waist_eef")
            ctrl.waist_pos_exp, ctrl.waist_att_exp = pose[:3], pose[3:6]
        if "left_eef_quat" in command:
            xyzrpy = _pose7_to_xyzrpy(_eef_pose7(command["left_eef_quat"], "left_eef_quat"))
            ctrl.arm_pos_exp_l, ctrl.arm_att_exp_l = xyzrpy[:3], xyzrpy[3:6]
        if "right_eef_quat" in command:
            xyzrpy = _pose7_to_xyzrpy(_eef_pose7(command["right_eef_quat"], "right_eef_quat"))
            ctrl.arm_pos_exp_r, ctrl.arm_att_exp_r = xyzrpy[:3], xyzrpy[3:6]
        if "left_gripper" in command:
            ctrl.cap_l = float(command["left_gripper"])
        if "right_gripper" in command:
            ctrl.cap_r = float(command["right_gripper"])
        if ACTION_CHASSIS_STOP_KEY in command or ACTION_BASE_VEL_KEY in command:
            if ACTION_BASE_VEL_KEY in command:
                vel = _as_float_list(command[ACTION_BASE_VEL_KEY], ACTION_BASE_VEL_KEY, 2)
            else:
                vel = [0.0, 0.0]
            if not self._chassis_enabled:
                vel = [0.0, 0.0]
            self._chassis_vel = vel

    def _mock_step(self) -> None:
        """mock 状态按实际时间差限速逼近控制目标。"""
        now = time.monotonic()
        dt = min(0.1, max(0.0, now - self._mock_last_step))
        self._mock_last_step = now
        if dt <= 0.0:
            return
        ctrl, st = self._mock_ctrl, self._mock_state
        joint_step = self._mock_joint_speed * dt
        tcp_step = self._mock_tcp_speed * dt

        def approach(cur: List[float], target: Sequence[float], step: float) -> None:
            for i in range(len(cur)):
                d = float(target[i]) - cur[i]
                cur[i] += max(-step, min(step, d))

        approach(st.q[0], ctrl.arm_q_exp_l, joint_step)
        approach(st.q[1], ctrl.arm_q_exp_r, joint_step)
        approach(st.waist, ctrl.waist_q_exp, joint_step)
        approach(st.head, ctrl.head_q_exp, joint_step)
        approach(st.epos_h[0], ctrl.arm_pos_exp_l + ctrl.arm_att_exp_l + [0.0], tcp_step)
        approach(st.epos_h[1], ctrl.arm_pos_exp_r + ctrl.arm_att_exp_r + [0.0], tcp_step)
        approach(st.epos_waist, ctrl.waist_pos_exp + ctrl.waist_att_exp + [0.0], tcp_step)
        approach(st.cap_rate, [ctrl.cap_l, ctrl.cap_r], 2.0 * dt)
        approach(st.base_vel, self._chassis_vel, 0.5 * dt)
        st.battery_level = 0.87

    # ── IRobotHardwareAdapter ────────────────────────────────────────

    def send_action(self, command: Mapping[str, Any]) -> None:
        """下发动作（r2c_to_device 映射后的键值）。

        导航扩展只触发 ``SeerNavClient`` 的异步任务，不进入灵龙 SDK 控制帧；
        普通动作键照常下发。硬件 ``dry_run`` 时导航也只打印、不提交。
        """
        unknown = sorted(k for k in command if k not in ACTION_KNOWN_KEYS)
        if unknown:
            raise ValueError(f"unknown lingloong action key(s): {unknown}")

        # 遥操会话开始 = 运动权切换：先取消导航并确认停稳，失败则拒绝遥操。
        teleop_cmd = command.get(ACTION_TELEOP_COMMAND_KEY)
        teleop_value = ""
        if isinstance(teleop_cmd, str):
            teleop_value = teleop_cmd.strip().lower()
        elif isinstance(teleop_cmd, Mapping):
            teleop_value = next(iter(teleop_cmd), "")
        if self._nav is not None:
            if teleop_value in ("start", "begin"):
                ok, reason = self._nav.cancel_and_wait_stopped()
                if not ok:
                    raise ValueError(f"teleop start rejected: {reason}")
            elif teleop_value in ("finish", "quit", "stop"):
                self._nav.release_teleop()

        nav_goal = command.get(ACTION_NAV_GOAL_KEY)
        nav_route = command.get(ACTION_NAV_ROUTE_KEY)
        nav_command = command.get(ACTION_NAV_COMMAND_KEY)
        nav_goal_id = command.get(ACTION_NAV_GOAL_ID_KEY)
        has_nav = bool(nav_goal or nav_route or nav_command)
        if has_nav:
            if self._nav is None:
                logger.warning("navigation command ignored: nav disabled or mock variant")
            elif not isinstance(nav_goal_id, str) or not nav_goal_id.strip():
                raise ValueError("navigation command requires a non-empty nav_goal_id")
            elif self._dry_run:
                logger.info(
                    "[DRY_RUN] navigation: goal_id=%s goal=%r route=%r command=%r",
                    nav_goal_id,
                    nav_goal,
                    nav_route,
                    nav_command,
                )
            else:
                if nav_command:
                    self._nav.submit_command(nav_goal_id, str(nav_command))
                elif nav_route:
                    route = nav_route
                    if isinstance(route, str):
                        route = json.loads(route)
                    if not isinstance(route, (list, tuple)):
                        raise ValueError("nav_route must be a JSON array of station names")
                    self._nav.submit_route(nav_goal_id, [str(s) for s in route])
                else:
                    self._nav.submit_goal(nav_goal_id, str(nav_goal))

        # 导航扩展只触发任务；剩余动作键仍按原链路下发（边走边动臂）。
        motion = {
            k: v
            for k, v in command.items()
            if k != ACTION_TELEOP_COMMAND_KEY and k not in ACTION_NAV_KEYS
        }
        if not motion:
            return

        if self._dry_run:
            logger.info(
                "[DRY_RUN] observation: %s",
                summarize_observation_for_log(self._last_observation),
            )
            logger.info("[DRY_RUN] action: %s", dict(motion))
            return

        if self.mock_enabled:
            self._mock_send(motion)
            self._mock_step()
            return

        robot = self._robot
        if robot is None:
            raise RuntimeError("lingloong adapter is not connected")
        with self._send_lock:
            self._apply_action_to_ctrl(motion)
            robot.send()

    # ── 命令 ─────────────────────────────────────────────────────────

    def stop_chassis(self) -> None:
        """底盘停车（base_vel 目标清零并立即下发）。"""
        self.send_action({ACTION_CHASSIS_STOP_KEY: True})

    def go_home(self) -> None:
        """全部关节回 home_pose + 底盘停车（阻塞发送 home_send_s 秒保持帧）。"""
        home = list(self._home_pose)
        command: Dict[str, Any] = {
            "left_joints": home[:N_ARM_JOINTS],
            "right_joints": home[N_ARM_JOINTS : 2 * N_ARM_JOINTS],
            "waist_joints": home[2 * N_ARM_JOINTS : 2 * N_ARM_JOINTS + N_WAIST_JOINTS],
            "head_joints": home[2 * N_ARM_JOINTS + N_WAIST_JOINTS :],
            ACTION_CHASSIS_STOP_KEY: True,
        }
        if self._dry_run:
            logger.info("[DRY_RUN] go_home: %s", command)
            return
        self.send_action(command)
        if self.mock_enabled:
            return
        robot = self._robot
        if robot is None:
            return
        period = 0.02
        frames = 0
        deadline = time.monotonic() + self._home_send_s
        # 持发送锁阻塞下发保持帧：go_home 期间控制线程的 action 下发串行化
        with self._send_lock:
            while time.monotonic() < deadline:
                robot.send()
                time.sleep(period)
                frames += 1
        logger.info("lingloong go_home done (%d keep-alive frames)", frames)

    def send_robot_mode_command(self, action: str) -> None:
        """灵龙模式包命令：enable_up / enable_down / normal / retract。"""
        if self._dry_run:
            logger.info("[DRY_RUN] robot_mode_command: %s", action)
            return
        if self.mock_enabled:
            logger.info("[MOCK] lingloong robot_mode_command: %s", action)
            return
        self._ensure_mode_manager()
        if self._mode_mgr is None:
            raise RuntimeError(
                "mode_manager disabled (config.mode_manager.enabled=false); "
                f"cannot execute {action!r}"
            )
        # 持发送锁阻塞执行（模式包时序耗时数秒）：期间控制线程的
        # action 下发在 _send_lock 上排队，避免与模式切换交叉发包
        with self._send_lock:
            if action == "enable_up":
                self._mode_mgr.robot_enable_up()
            elif action == "enable_down":
                self._mode_mgr.robot_enable_down()
            elif action == "normal":
                self._mode_mgr.robot_normal_mode()
            elif action == "retract":
                self._mode_mgr.robot_retract_mode()
            else:
                raise ValueError(f"unknown lingloong robot mode action: {action!r}")
        logger.info("lingloong robot mode command done: %s", action)


class LingLoongMockAdapter(LingLoongHardwareAdapter):
    """软件仿真适配器（entry point ``lingloong_mock``）。

    无 socket、无 SDK：mock 控制帧/状态帧在进程内闭环，动作目标限速
    平滑逼近，观测/动作与真机面同一上层逻辑，用于无硬件 dry-run 联调
    与 CI 冒烟。``sdk_root``/网络配置均不需要；默认关闭 dry_run 使动作
    可推进 mock 状态。
    """

    mock_enabled = True

    def __init__(self, config: Mapping[str, Any], _config_dir: str = "") -> None:
        merged = dict(config or {})
        merged.pop("sdk_root", None)
        merged.setdefault("dry_run", False)
        merged.setdefault("chassis", {"enabled": True})
        super().__init__(merged, _config_dir=_config_dir)

    def connect(self) -> None:
        if self._connected:
            return
        self._mock_last_step = time.monotonic()
        self._connected = True
        logger.info("lingloong MOCK adapter connected (in-process simulation)")

    def disconnect(self) -> None:
        self._connected = False
        logger.info("lingloong MOCK adapter disconnected")


def create_lingloong_adapter(
    config: Mapping[str, Any], **extra_kwargs: Any
) -> LingLoongHardwareAdapter:
    """Entry-point factory for the real-robot adapter (r2c_sdk.adapters).

    ``raw_sdk_robot_factory`` 等仅 SDK 内部其它类型使用的注入参数在此
    剥除，``_config_dir``（相对 sdk_root 解析基准）正常透传。
    """
    extra_kwargs.pop("raw_sdk_robot_factory", None)
    return LingLoongHardwareAdapter(config=dict(config or {}), **extra_kwargs)


def create_lingloong_mock_adapter(
    config: Mapping[str, Any], **extra_kwargs: Any
) -> LingLoongMockAdapter:
    """Entry-point factory for the software-simulation adapter."""
    extra_kwargs.pop("raw_sdk_robot_factory", None)
    return LingLoongMockAdapter(config=dict(config or {}), **extra_kwargs)
