#!/usr/bin/env python3
"""灵龙-H（LingLoong-H）cloud adapter 示例。

充当**云端**：通过 R2C SDK 订阅机器人侧 Observations，每收到一帧就用
**round-robin** 方式回发一条**预制安全动作** Action，用于在没有真实
AI 模型时验证「云 → 机器人」下行链路与数据格式。

遵循 `skills/r2c/references/r2c-custom-robot.md` §8 强制要求：
- 必须 ≥3 个安全位置预制动作（少于 3 报错）
- 每次收到观测时 round-robin 发送这些预制动作
- 禁止使用定时器循环（动作由观测到达驱动，不是固定频率）

支持三种控制模式（--control-mode 选择）：

joint 模式（默认；关节 + 夹爪）:
    joint_states.position        = 20 关节 [左臂 7, 右臂 7, 腰 4, 头 2] 弧度
    end_effector_states.position = [left_gripper, right_gripper] 0~1
    预制位姿取灵龙 SDK 控制帧默认安全位 + 小幅偏移（肩 roll 方向按
    左右镜像：左臂非负 / 右臂非正）。⚠️ 上真机前先 dry_run 比对，
    并按现场标定结果替换数值。

cartesian 模式（末端位姿 + 夹爪）:
    end_effector_poses.left_ee/right_ee/waist_ee.pose = 6 维 xyzrpy
    （与观测 epos 同源同帧，原样直发不做四元数转换）。无现场实测位姿
    时以**观测首帧当前末端**为基准生成 3 组 ±2cm 微小偏移目标，
    就地微动演示末端通道（安全优先，不做大幅未知位姿）。

chassis 模式（底盘速度演示）:
    extensions.chassis_vel = {dtype: FLOAT32, shape: [2], data: <vx, w>}
    默认只发 [0, 0] 停车帧（验证扩展通道与停车）；现场确认安全后可用
    --chassis-vx / --chassis-w 显式给出持续速度。观测 extensions.chassis
    可回读底盘实际 [vx, w, battery]。

用法：
    python examples/lingloong/cloud_adapter.py [--control-mode joint] \
        [--chunk-size 60] [--chassis-vx 0.0] [--chassis-w 0.0]
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import os
import struct
import time
import uuid
from typing import Any, Dict, List, Sequence

# _cloud_adapter_common 位于 examples/（本脚本上一级目录）。直接运行脚本时用
# 文件路径显式加载，避免在运行时修改 sys.path（导入内省）。
try:
    from _cloud_adapter_common import build_parser, normalize_for_logging
except ImportError:  # pragma: no cover - 仅直接脚本运行时触发
    _COMMON_FILE = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "_cloud_adapter_common.py"
    )
    _COMMON_SPEC = importlib.util.spec_from_file_location("_cloud_adapter_common", _COMMON_FILE)
    if _COMMON_SPEC is None or _COMMON_SPEC.loader is None:  # pragma: no cover - 共享模块缺失
        raise
    _COMMON_MODULE = importlib.util.module_from_spec(_COMMON_SPEC)
    _COMMON_SPEC.loader.exec_module(_COMMON_MODULE)
    build_parser = _COMMON_MODULE.build_parser
    normalize_for_logging = _COMMON_MODULE.normalize_for_logging

logger = logging.getLogger(__name__)

ADAPTER_NAME = "LingLoongCloudAdapter"
DEFAULT_PROJECT_ID = "r2c"
DEFAULT_DEVICE_ID = "local"
DEFAULT_CLIENT_ID = "lingloong-cloud-adapter"

MODE_JOINT = "joint"
MODE_CARTESIAN = "cartesian"
MODE_CHASSIS = "chassis"
MODE_SEQ6 = "seq6"
MODE_NAV = "nav"
CHUNK_SIZE = 60                     # 30Hz × 2s（publish_hz × 2）

# ── 6 组动作序列（12 步往返）─────────────────────────────────────────
# 关节 A → 关节 B → 关节 C → 末端 C → 末端 B → 末端 A →
# 末端 A → 末端 B → 末端 C → 关节 C → 关节 B → 关节 A → 循环。
# B = 观测到的当前位姿（首次观测快照）；A = B + Δ；C = B − Δ。
SEQ6_STEPS: List[tuple] = [
    ("joint", +1), ("joint", 0), ("joint", -1),
    ("eef", -1), ("eef", 0), ("eef", +1),
    ("eef", +1), ("eef", 0), ("eef", -1),
    ("joint", -1), ("joint", 0), ("joint", +1),
]
SEQ6_JOINT_DELTA_RAD = 0.1          # 关节偏移 ±0.1 rad（约 5.7°）
SEQ6_EEF_POS_DELTA_M = 0.02         # 末端位置偏移 ±2cm
SEQ6_EEF_RPY_DELTA_RAD = 0.03       # 末端姿态偏移 ±0.03 rad
# 夹爪随 A/B/C 组开合：A(+1)=1 张开、B(0)=0.5 半闭、C(−1)=0 闭合
SEQ6_GRIPPER_BY_SIGN = {1: 1.0, 0: 0.5, -1: 0.0}

# ── 灵龙关节布局（与机器人侧观测一致）──────────────────────────────
N_ARM_JOINTS = 7
N_WAIST_JOINTS = 4
N_HEAD_JOINTS = 2
N_JOINTS = 2 * N_ARM_JOINTS + N_WAIST_JOINTS + N_HEAD_JOINTS   # 20

LINGLOONG_JOINT_NAMES: List[str] = (
    [f"left_arm_j{i + 1}" for i in range(N_ARM_JOINTS)]
    + [f"right_arm_j{i + 1}" for i in range(N_ARM_JOINTS)]
    + [f"waist_j{i + 1}" for i in range(N_WAIST_JOINTS)]
    + [f"head_j{i + 1}" for i in range(N_HEAD_JOINTS)]
)
GRIPPER_NAMES = ["left_gripper", "right_gripper"]
EEF_POSE_NAMES = ["left_ee", "right_ee", "waist_ee"]

# home 位（取灵龙 SDK 控制帧默认安全位；腰部全零会撞 URDF 限位）
_HOME_LEFT_ARM = [0.0, 0.35, 0.0, 0.0, 0.0, 0.0, 0.0]
_HOME_RIGHT_ARM = [0.0, -0.35, 0.0, 0.0, 0.0, 0.0, 0.0]
_HOME_WAIST = [-0.2, 0.4, -0.2, 0.0]
_HOME_HEAD = [0.0, 0.1745]
# 夹爪默认张开（0 闭合、1 张开）
DEFAULT_GRIPPER = 1.0


def _mirror_arm(left: Sequence[float]) -> List[float]:
    """左臂关节 → 右臂镜像（shoulder_roll 等方向性关节取反号）。"""
    out = [float(v) for v in left]
    out[1] = -out[1]          # shoulder_roll：左非负 / 右非正
    out[3] = out[3]           # elbow 同向（URDF 限位左右一致）
    return out


# joint 模式预制安全位姿（≥3 组；数值取 SDK 默认安全位 + 小幅偏移，
# ⚠️ 现场标定后按需替换）
_PREDEFINED_JOINT: List[Dict[str, Any]] = [
    {
        "name": "pose#1 home/默认安全位",
        "left": list(_HOME_LEFT_ARM),
        "right": list(_HOME_RIGHT_ARM),
        "waist": list(_HOME_WAIST),
        "head": list(_HOME_HEAD),
    },
    {
        "name": "pose#2 双臂小幅抬升",
        "left": [0.15, 0.6, 0.0, 0.6, 0.0, 0.3, 0.0],
        "right": [-0.15, -0.6, 0.0, 0.6, 0.0, 0.3, 0.0],
        "waist": list(_HOME_WAIST),
        "head": list(_HOME_HEAD),
    },
    {
        "name": "pose#3 腰部偏转+展臂",
        "left": [0.3, 0.8, 0.0, 0.9, 0.0, 0.4, 0.0],
        "right": [-0.3, -0.8, 0.0, 0.9, 0.0, 0.4, 0.0],
        "waist": [-0.2, 0.4, -0.2, 0.3],
        "head": [0.0, 0.1745],
    },
]


def validate_predefined(predefined: List[Dict[str, Any]]) -> None:
    """规范 §8：少于 3 个安全位置应报错；并校验每组关节维数。"""
    if len(predefined) < 3:
        raise ValueError(
            f"至少需要 3 个预制安全位姿（r2c-custom-robot.md §8），当前只有 "
            f"{len(predefined)} 个"
        )
    for i, pose in enumerate(predefined):
        for key, expect in (
            ("left", N_ARM_JOINTS),
            ("right", N_ARM_JOINTS),
            ("waist", N_WAIST_JOINTS),
            ("head", N_HEAD_JOINTS),
        ):
            if len(pose[key]) != expect:
                raise ValueError(
                    f"pose#{i + 1} {key} 应为 {expect} 关节，实际 {len(pose[key])}"
                )


def build_joint_action(
    now_ms: int,
    joint_names: Sequence[str],
    gripper: float,
    pose: Dict[str, Any],
    chunk_size: int,
) -> Any:
    """构建关节模式 Action（20 关节 + 双夹爪，扩展为 chunk_size 步）。"""
    from cloudrobo_r2c.common.models import Actions

    arm = [float(v) for v in pose["left"] + pose["right"] + pose["waist"] + pose["head"]]
    payload: Dict[str, Any] = {
        "timestamp": now_ms,
        "chunk_size": chunk_size,
        "joint_states": {
            "names": list(joint_names) or list(LINGLOONG_JOINT_NAMES),
            "position": [arm] * chunk_size,
            "velocity": [[0.0] * N_JOINTS] * chunk_size,
            "torque": [[0.0] * N_JOINTS] * chunk_size,
        },
        "end_effector_poses": {},
        "end_effector_states": {
            "names": list(GRIPPER_NAMES),
            "position": [[gripper, gripper]] * chunk_size,
        },
        "localization": {"odom_pose": [], "map_pose": []},
    }
    return Actions.from_dict(payload)


def build_cartesian_action(
    now_ms: int,
    baseline: Dict[str, List[float]],
    gripper: float,
    variant: int,
    chunk_size: int,
) -> Any:
    """构建末端模式 Action（以观测基准位姿 ±2cm 微偏移，xyzrpy 直发）。

    variant 0=基准 / 1=z+2cm / 2=y+2cm（就地微动，安全演示通道）。
    """
    from cloudrobo_r2c.common.models import Actions

    def shifted(pose: Sequence[float]) -> List[float]:
        out = [float(v) for v in pose[:6]]
        if variant == 1:
            out[2] += 0.02
        elif variant == 2:
            out[1] += 0.02
        return out

    poses = {
        "left_ee": shifted(baseline["left"]),
        "right_ee": shifted(baseline["right"]),
        "waist_ee": shifted(baseline["waist"]),
    }
    payload: Dict[str, Any] = {
        "timestamp": now_ms,
        "chunk_size": chunk_size,
        "joint_states": {"names": [], "position": [], "velocity": [], "torque": []},
        "end_effector_poses": {
            name: {"pose": [poses[name]] * chunk_size} for name in EEF_POSE_NAMES
        },
        "end_effector_states": {
            "names": list(GRIPPER_NAMES),
            "position": [[gripper, gripper]] * chunk_size,
        },
        "localization": {"odom_pose": [], "map_pose": []},
    }
    return Actions.from_dict(payload)


def build_chassis_action(
    now_ms: int,
    vx: float,
    w: float,
    chunk_size: int,
) -> Any:
    """构建底盘模式 Action（extensions.chassis_vel = FLOAT32 × 2）。"""
    from cloudrobo_r2c.common.models import Actions

    payload: Dict[str, Any] = {
        "timestamp": now_ms,
        "chunk_size": chunk_size,
        "joint_states": {"names": [], "position": [], "velocity": [], "torque": []},
        "end_effector_poses": {},
        "end_effector_states": {"names": [], "position": []},
        "localization": {"odom_pose": [], "map_pose": []},
        "extensions": {
            "chassis_vel": {
                "dtype": "FLOAT32",
                "shape": [2],
                "data": struct.pack("<2f", float(vx), float(w)),
                "mime_type": "",
            }
        },
    }
    return Actions.from_dict(payload)


def build_nav_action(
    now_ms: int,
    goal_id: str,
    *,
    station: str | None = None,
    route: Sequence[str] | None = None,
    chunk_size: int = 1,
) -> Any:
    """构建 SEER 站点导航 Action（action.extensions，STRING 扩展）。

    只发一帧：goal_id 是云端生成的导航请求 id（不使用 timestamp）；
    station 与 route 二选一，route 优先。
    """
    from cloudrobo_r2c.common.models import Actions

    if route:
        extensions = {
            "nav_route": {
                "dtype": "STRING",
                "shape": [],
                "data": json.dumps(list(route)).encode("utf-8"),
            }
        }
    elif station:
        extensions = {
            "nav_goal": {
                "dtype": "STRING",
                "shape": [],
                "data": station.encode("utf-8"),
            }
        }
    else:
        raise ValueError("nav mode needs --nav-station or --nav-route")
    extensions["nav_goal_id"] = {
        "dtype": "STRING",
        "shape": [],
        "data": goal_id.encode("utf-8"),
    }
    payload: Dict[str, Any] = {
        "timestamp": now_ms,
        "chunk_size": chunk_size,
        "joint_states": {"names": [], "position": [], "velocity": [], "torque": []},
        "end_effector_poses": {},
        "end_effector_states": {"names": [], "position": []},
        "localization": {"odom_pose": [], "map_pose": []},
        "extensions": extensions,
    }
    return Actions.from_dict(payload)


def _extract_eef_baseline(observation: Any) -> Dict[str, List[float]]:
    """从观测抓当前末端位姿（cartesian 基准；缺失时报错提示）。"""
    try:
        names = list(observation.end_effector_poses.names)
        poses = observation.end_effector_poses.pose
        by_name = {name: [float(v) for v in pose] for name, pose in zip(names, poses)}
    except Exception as exc:
        raise ValueError(
            "cartesian mode needs end_effector_poses in observations "
            "(left_ee/right_ee/waist_ee); got none"
        ) from exc
    missing = [n for n in EEF_POSE_NAMES if n not in by_name]
    if missing:
        raise ValueError(f"cartesian mode missing eef poses: {missing}")
    return {name: by_name[name] for name in EEF_POSE_NAMES}


def build_seq6_joint_action(
    now_ms: int,
    joint_names: Sequence[str],
    gripper: float,
    base_joints: Sequence[float],
    sign: int,
    chunk_size: int,
) -> Any:
    """seq6 关节动作：以当前位姿为基准加 ±Δ（sign=0 即原样回显 B 组）。"""
    from cloudrobo_r2c.common.models import Actions

    joints = [float(v) for v in base_joints]
    if sign:
        joints = [v + float(sign) * SEQ6_JOINT_DELTA_RAD for v in joints]
    payload: Dict[str, Any] = {
        "timestamp": now_ms,
        "chunk_size": chunk_size,
        "joint_states": {
            "names": list(joint_names) or list(LINGLOONG_JOINT_NAMES),
            "position": [joints] * chunk_size,
            "velocity": [[0.0] * len(joints)] * chunk_size,
            "torque": [[0.0] * len(joints)] * chunk_size,
        },
        "end_effector_poses": {},
        "end_effector_states": {
            "names": list(GRIPPER_NAMES),
            "position": [[gripper, gripper]] * chunk_size,
        },
        "localization": {"odom_pose": [], "map_pose": []},
    }
    return Actions.from_dict(payload)


def build_seq6_eef_action(
    now_ms: int,
    base_eef: Dict[str, List[float]],
    gripper: float,
    sign: int,
    chunk_size: int,
) -> Any:
    """seq6 末端动作：以当前位姿为基准，z/yaw 加 ±Δ（sign=0 即原样回显 B 组）。"""
    from cloudrobo_r2c.common.models import Actions

    poses = {}
    for name in EEF_POSE_NAMES:
        pose = [float(v) for v in base_eef[name][:6]]
        if sign:
            pose[2] += float(sign) * SEQ6_EEF_POS_DELTA_M
            pose[5] += float(sign) * SEQ6_EEF_RPY_DELTA_RAD
        if name == "waist_ee":
            # 腰部末端横滚（roll, pose[3]）恒为 0
            pose[3] = 0.0
        poses[name] = pose
    payload: Dict[str, Any] = {
        "timestamp": now_ms,
        "chunk_size": chunk_size,
        "joint_states": {"names": [], "position": [], "velocity": [], "torque": []},
        "end_effector_poses": {
            name: {"pose": [poses[name]] * chunk_size} for name in EEF_POSE_NAMES
        },
        "end_effector_states": {
            "names": list(GRIPPER_NAMES),
            "position": [[gripper, gripper]] * chunk_size,
        },
        "localization": {"odom_pose": [], "map_pose": []},
    }
    return Actions.from_dict(payload)


def load_home_pose(robot_config_path: str, expect: int = N_JOINTS) -> List[float]:
    """读取 robot_config 的 hardware.config.home_pose（20 关节，含腰部 4 轴）。

    home_pose 必须是**关节角**（不是末端位姿）：末端位姿逆解可能多解，
    与实际 home 关节不一致；seq6 的关节组以此为基准（A/C = home ± Δ）。
    """
    import yaml

    with open(robot_config_path, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    home = ((cfg or {}).get("hardware") or {}).get("config", {}).get("home_pose")
    if not home:
        raise ValueError(f"home_pose not found in {robot_config_path}")
    values = [float(v) for v in home]
    if len(values) != expect:
        raise ValueError(
            f"home_pose in {robot_config_path} has {len(values)} joints "
            f"(expect {expect}, 含腰部 4 轴)"
        )
    return values


def run_lingloong_cloud_adapter(args: argparse.Namespace) -> None:
    """订阅观测，round-robin 回发预制动作（观测驱动，无定时器）。"""
    from cloudrobo_r2c import ClientConfig, R2CClient

    mode = args.control_mode
    if mode not in (MODE_JOINT, MODE_CARTESIAN, MODE_CHASSIS, MODE_SEQ6, MODE_NAV):
        raise ValueError(f"unknown control mode: {mode!r}")
    if mode == MODE_JOINT:
        validate_predefined(_PREDEFINED_JOINT)
    if mode == MODE_NAV and not (args.nav_station or args.nav_route):
        raise ValueError("nav mode needs --nav-station or --nav-route")
    if mode == MODE_NAV and args.nav_station and args.nav_route:
        raise ValueError("nav mode accepts either --nav-station or --nav-route, not both")
    home_pose: List[float] = []
    if mode == MODE_SEQ6:
        # 关节组基准取 home_pose（20 关节含腰）；避免末端逆解多解不一致。
        # 候选顺序：部署现场 config（repo 根/config）→ 示例模板；可用
        # --home-config 显式指定。
        here = os.path.dirname(os.path.abspath(__file__))
        candidates = [
            # 部署现场配置（repo 根/config）：含现场标定的 home_pose
            os.path.join(here, "..", "..", "..", "..", "config", "robot_config.yaml"),
            # 示例模板（未部署现场配置时兜底）
            os.path.join(here, "config", "robot_config.yaml"),
        ]
        home_path = args.home_config or next(
            (p for p in candidates if os.path.exists(p)), candidates[0]
        )
        try:
            home_pose = load_home_pose(home_path)
            logger.info(
                "seq6 home_pose loaded (%s): waist=%s",
                os.path.abspath(home_path),
                [round(v, 3) for v in home_pose[14:18]],
            )
        except Exception as exc:
            logger.warning(
                "seq6 home_pose load failed (%s): %s; falling back to "
                "calibration-captured joints",
                home_path,
                exc,
            )
    if mode == MODE_CHASSIS and (args.chassis_vx or args.chassis_w):
        logger.warning(
            "chassis mode will STREAM vx=%.2f w=%.2f — confirm the floor "
            "around the robot is clear before continuing",
            args.chassis_vx,
            args.chassis_w,
        )

    config = ClientConfig(
        project_id=args.project_id,
        device_id=args.device_id,
        client_id=args.client_id,
        endpoint_role="connect",
        endpoints=["tcp/127.0.0.1:7447"],
        mode="peer",
    )
    logger.info(
        "[%s] Connecting: project=%s, device=%s, client=%s, mode=%s, "
        "chunk_size=%d",
        ADAPTER_NAME,
        args.project_id,
        args.device_id,
        args.client_id,
        mode,
        args.chunk_size,
    )
    client = R2CClient.connect(config)

    action_index = 0
    nav_sent = False
    eef_baseline: Dict[str, List[float]] = {}
    joint_baseline: List[float] = []
    gripper = DEFAULT_GRIPPER
    # seq6 两阶段状态：先单独执行 3 个末端动作（A/B/C）并采集各自执行后的
    # 实际关节角；随后循环时关节 A/C 直接用该采集值，保证「末端 A↔关节 A、
    # 末端 C↔关节 C」是同一状态。
    seq6_calib_order = ("A", "B", "C")
    seq6_eef_sign = {"A": +1, "B": 0, "C": -1}
    seq6_joint_by_group: Dict[str, List[float]] = {}
    seq6_pending_group = None
    seq6_loop_index = 0
    seq6_base_eef: Dict[str, List[float]] = {}

    def on_observation(observation: Any) -> None:
        nonlocal action_index, eef_baseline, gripper, joint_baseline
        nonlocal seq6_joint_by_group, seq6_pending_group, seq6_loop_index
        nonlocal seq6_base_eef, nav_sent

        if logger.isEnabledFor(logging.DEBUG):
            normalized = normalize_for_logging(observation)
            logger.debug(
                "\n=== Received observation ===\n%s\n============================",
                json.dumps(normalized, ensure_ascii=False, indent=2),
            )
        now_ms = int(time.time() * 1000)
        if mode == MODE_NAV:
            if nav_sent:
                return
            goal_id = args.nav_goal_id or str(uuid.uuid4())
            action = build_nav_action(
                now_ms=now_ms,
                goal_id=goal_id,
                station=args.nav_station,
                route=(
                    [s.strip() for s in args.nav_route.split(",") if s.strip()]
                    if args.nav_route
                    else None
                ),
                chunk_size=1,
            )
            client.publish_actions(action)
            nav_sent = True
            logger.info(
                "[%s] Sent navigation action: goal_id=%s station=%r route=%r "
                "(status on state/navigation_states)",
                ADAPTER_NAME,
                goal_id,
                args.nav_station,
                args.nav_route,
            )
            return
        index = action_index % (len(SEQ6_STEPS) if mode == MODE_SEQ6 else (3 if mode != MODE_CHASSIS else 1))
        if mode == MODE_SEQ6:
            # 阶段 1（标定）：先单独执行 3 个末端动作 A→B→C，每步执行后的
            # 观测关节即该组结果 —— 保证「末端 A ↔ 关节 A、末端 C ↔ 关节 C」
            # 是同一状态（关节组不再用 B±Δ 近似）。
            if not seq6_base_eef:
                try:
                    seq6_base_eef = _extract_eef_baseline(observation)
                except Exception:
                    seq6_base_eef = {}
                if seq6_base_eef:
                    logger.info(
                        "seq6 baseline eef captured: left=%s",
                        [round(v, 3) for v in seq6_base_eef["left"][:6]],
                    )
            if seq6_pending_group is not None:
                try:
                    joints_now = [
                        float(v) for v in observation.joint_states.position
                    ]
                except Exception:
                    joints_now = []
                if len(joints_now) == N_JOINTS:
                    seq6_joint_by_group[seq6_pending_group] = joints_now
                    logger.info(
                        "seq6 calib: captured joints for group %s "
                        "(waist_j1..j4=%s)",
                        seq6_pending_group,
                        [round(v, 3) for v in joints_now[14:18]],
                    )
                    if home_pose:
                        dev = max(
                            abs(a - b) for a, b in zip(joints_now, home_pose)
                        )
                        log = logger.warning if dev > 0.2 else logger.info
                        log(
                            "seq6 calib: group %s max deviation from "
                            "home_pose = %.3f rad",
                            seq6_pending_group,
                            dev,
                        )
                seq6_pending_group = None
            if len(seq6_joint_by_group) < len(seq6_calib_order):
                group = seq6_calib_order[len(seq6_joint_by_group)]
                if not seq6_base_eef:
                    return
                sign = seq6_eef_sign[group]
                action = build_seq6_eef_action(
                    now_ms=now_ms,
                    base_eef=seq6_base_eef,
                    gripper=SEQ6_GRIPPER_BY_SIGN[sign],
                    sign=sign,
                    chunk_size=args.chunk_size,
                )
                client.publish_actions(action)
                seq6_pending_group = group
                action_index += 1
                logger.info(
                    "[%s] seq6 calib: sent eef %s (sign=%+d), waiting joints",
                    ADAPTER_NAME, group, sign,
                )
                return
            # 阶段 2（循环）：12 步往返；关节步直接用采集到的关节 A/B/C，
            # 末端步用 eef A/B/C（腰部末端横滚恒 0）。
            kind, sign = SEQ6_STEPS[seq6_loop_index]
            seq6_loop_index = (seq6_loop_index + 1) % len(SEQ6_STEPS)
            group = {1: "A", 0: "B", -1: "C"}[sign]
            step_gripper = SEQ6_GRIPPER_BY_SIGN.get(sign, gripper)
            if kind == "joint":
                # 关节组基准用「末端动作执行后采集的实际关节」（含腰部 4 轴
                # 与头部 2 轴）：末端 A/C 与关节 A/C 为同一状态。home_pose
                # 仅作采集失败时的兜底与标定偏差对照。
                captured = seq6_joint_by_group.get(group)
                if captured:
                    joints_base, joints_sign = captured, 0
                elif home_pose:
                    joints_base, joints_sign = home_pose, sign
                else:
                    return
                try:
                    joint_names = list(observation.joint_states.names)
                except Exception:
                    joint_names = []
                if len(joint_names) != N_JOINTS:
                    joint_names = list(LINGLOONG_JOINT_NAMES)
                action = build_seq6_joint_action(
                    now_ms=now_ms,
                    joint_names=joint_names,
                    gripper=step_gripper,
                    base_joints=joints_base,
                    sign=joints_sign,
                    chunk_size=args.chunk_size,
                )
            else:
                action = build_seq6_eef_action(
                    now_ms=now_ms,
                    base_eef=seq6_base_eef,
                    gripper=step_gripper,
                    sign=sign,
                    chunk_size=args.chunk_size,
                )
            client.publish_actions(action)
            action_index += 1
            logger.info(
                "[%s] seq6 step: %s group=%s (waist_ee roll=0)",
                ADAPTER_NAME, kind, group,
            )
            return
        elif mode == MODE_JOINT:
            try:
                joint_names = list(observation.joint_states.names)
            except Exception:
                joint_names = []
            if len(joint_names) != N_JOINTS:
                joint_names = list(LINGLOONG_JOINT_NAMES)
            action = build_joint_action(
                now_ms=now_ms,
                joint_names=joint_names,
                gripper=gripper,
                pose=_PREDEFINED_JOINT[index],
                chunk_size=args.chunk_size,
            )
            detail = f"left_j1={_PREDEFINED_JOINT[index]['left'][0]:.3f}"
        elif mode == MODE_CARTESIAN:
            if not eef_baseline:
                eef_baseline = _extract_eef_baseline(observation)
                logger.info(
                    "cartesian baseline captured: left=%s",
                    [round(v, 3) for v in eef_baseline["left"]],
                )
            action = build_cartesian_action(
                now_ms=now_ms,
                baseline=eef_baseline,
                gripper=gripper,
                variant=index,
                chunk_size=args.chunk_size,
            )
            detail = f"variant={index} (+0/2cm z/+2cm y)"
        else:
            action = build_chassis_action(
                now_ms=now_ms,
                vx=args.chassis_vx,
                w=args.chassis_w,
                chunk_size=args.chunk_size,
            )
            detail = f"vx={args.chassis_vx:.2f} w={args.chassis_w:.2f}"

        client.publish_actions(action)
        action_index += 1
        logger.info("[%s] Sent %s action #%d: %s", ADAPTER_NAME, mode, index, detail)

    client.subscribe_observations(on_observation, target_device_id=args.device_id)
    logger.info(
        "[%s] Subscribed: %s/%s/inference/observations; waiting (Ctrl+C to stop)",
        ADAPTER_NAME,
        args.project_id,
        args.device_id,
    )

    start = time.time()
    try:
        while True:
            if args.duration > 0 and time.time() - start >= args.duration:
                logger.info("[%s] Duration reached, stopping.", ADAPTER_NAME)
                break
            time.sleep(1)
    except KeyboardInterrupt:
        logger.info("[%s] Interrupted by user.", ADAPTER_NAME)
    finally:
        client.close()
        logger.info("[%s] Closed.", ADAPTER_NAME)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = build_parser(
        description="LingLoong-H cloud adapter: round-robin safe actions "
        "(joint / cartesian / chassis)",
        default_project_id=DEFAULT_PROJECT_ID,
        default_device_id=DEFAULT_DEVICE_ID,
        default_client_id=DEFAULT_CLIENT_ID,
        help_project_id="R2C project id",
        help_device_id="R2C device id",
        help_client_id="client id of this cloud adapter",
        help_duration="stop after N seconds (0 = run until Ctrl+C)",
    )
    parser.add_argument(
        "--control-mode",
        choices=(MODE_SEQ6, MODE_JOINT, MODE_CARTESIAN, MODE_CHASSIS, MODE_NAV),
        default=MODE_SEQ6,
        help="seq6 (default): 6-group round-trip sequence — joint A→B→C, eef "
        "C→B→A, eef A→B→C, joint C→B→A (B = current pose snapshot, A/C = "
        "±Δ); joint: 20-joint poses; cartesian: eef poses baseline-echo ±2cm; "
        "chassis: extensions.chassis_vel stream; nav: one SEER station "
        "navigation action",
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=CHUNK_SIZE,
        help="action chunk size (default 60 = 30Hz x 2s)",
    )
    parser.add_argument(
        "--nav-station",
        type=str,
        default=None,
        help="nav mode: single station name, e.g. LM1",
    )
    parser.add_argument(
        "--nav-route",
        type=str,
        default=None,
        help="nav mode: comma-separated fixed route, e.g. LM4,LM7,LM1",
    )
    parser.add_argument(
        "--nav-goal-id",
        type=str,
        default=None,
        help="nav mode: navigation request id (default: generated UUID)",
    )
    parser.add_argument(
        "--chassis-vx",
        type=float,
        default=0.0,
        help="chassis mode linear velocity (m/s); default 0 = stop frames only",
    )
    parser.add_argument(
        "--chassis-w",
        type=float,
        default=0.0,
        help="chassis mode angular velocity (rad/s); default 0 = stop frames only",
    )
    parser.add_argument(
        "--home-config",
        type=str,
        default=None,
        help="seq6: robot_config path whose hardware.config.home_pose (20 joints, "
        "incl. waist) is the joint-group baseline (default: sibling "
        "config/robot_config.yaml)",
    )
    return parser.parse_args(argv)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = parse_args()
    run_lingloong_cloud_adapter(args)


if __name__ == "__main__":
    main()
