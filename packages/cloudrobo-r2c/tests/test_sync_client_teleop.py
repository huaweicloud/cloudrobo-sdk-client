"""Teleop session gating tests for the SDK execution path (plan B).

验证设计 §3.3.1.2 的会话门控：

- 会话活跃期（RUNNING/PAUSED）``inference/actions`` 不被消费（不执行、
  不缓存）：RUNNING 只执行遥操动作，PAUSED 整体保持位姿；
- ``teleop/actions`` 动作帧仅在 RUNNING 且 ``session_id`` 匹配时驱动设备；
- pause 全停、resume 恢复、finish/quit 回到 IDLE（策略动作恢复执行）；
- 未声明 ``teleop_to_device`` 段的机器人不订阅 ``teleop/actions``。

使用测试内的最小双臂适配器（记录遥操下发的设备命令并即时生效）与内联
teleop 配置，不绑定任何具体机器人、真机或厂商 SDK。
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from cloudrobo_r2c.common.models import Actions, TeleopFrame

pytestmark = pytest.mark.skipif(TeleopFrame is None, reason="teleop wrapper unavailable")

LEFT_POSE = [0.42, 0.33, 1.07, 0.24, 0.75, -0.57, 0.24]
RIGHT_POSE = [0.44, -0.33, 1.02, -0.61, -0.19, -0.46, 0.62]
REST_POSE = [0.3, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]

# 双臂遥操配置段（与机器人配置文件里的 teleop_to_device 同构）：命令帧只出
# 会话字段；位姿与夹爪左右分开，未握持的手不产出键。
TELEOP_CONFIG: Dict[str, Any] = {
    "translator": {"type": "configurable"},
    "teleop_to_device": {
        "mappings": [
            {
                "target": "teleop_command",
                "source": "command",
                "use_assign_dotted": False,
                "required": False,
            },
            {
                "target": "left_pose_cmd_ee",
                "source": "end_effector_poses.left.pose",
                "use_assign_dotted": False,
                "required": False,
            },
            {
                "target": "right_pose_cmd_ee",
                "source": "end_effector_poses.right.pose",
                "use_assign_dotted": False,
                "required": False,
            },
            {
                "target": "left_gripper",
                "source": "end_effector_states.left.position",
                "use_assign_dotted": False,
                "required": False,
            },
            {
                "target": "right_gripper",
                "source": "end_effector_states.right.position",
                "use_assign_dotted": False,
                "required": False,
            },
        ]
    },
}


class _FakeDualArmAdapter:
    """测试用最小双臂适配器：遥操下发的设备命令记录后即时生效。"""

    def __init__(self) -> None:
        self.pose = [list(REST_POSE), list(REST_POSE)]
        self.gripper = [0.5, 0.5]
        self.joint_positions = [0.0] * 14
        self.sent: List[Dict[str, Any]] = []

    def connect(self) -> None:
        pass

    def disconnect(self) -> None:
        pass

    def get_observation(self) -> Dict[str, Any]:
        return {
            "joint_positions": list(self.joint_positions),
            "gripper_positions": list(self.gripper),
            "ee_poses_data": {
                "names": ["left", "right"],
                "pose": [list(pose) for pose in self.pose],
            },
        }

    def send_action(self, command) -> None:
        self.sent.append(dict(command))
        for side, index in (("left", 0), ("right", 1)):
            pose = command.get(f"{side}_pose_cmd_ee")
            if pose is not None:
                self.pose[index] = list(pose)
            gripper = command.get(f"{side}_gripper")
            if gripper is not None:
                self.gripper[index] = float(gripper)


class _FakeTransport:
    def __init__(self) -> None:
        self.published: List[tuple] = []
        self.subscriptions: List[tuple] = []

    def publish(self, topic: str, payload: bytes) -> None:
        self.published.append((topic, payload))

    def subscribe(self, topic: str, handler: Any) -> None:
        self.subscriptions.append((topic, handler))


def _actions_chunk(chunk_size: int = 2) -> Actions:
    return Actions.from_dict(
        {
            "timestamp": 1,
            "id": 1,
            "chunk_size": chunk_size,
            "joint_states": {
                "names": [],
                "position": [0.1] * 14,
                "velocity": [],
                "torque": [],
            },
            "end_effector_states": {
                "names": [],
                "position": [0.4, 0.6],
                "velocity": [],
                "torque": [],
            },
            "end_effector_poses": {},
            "localization": {"odom_pose": [], "map_pose": []},
            "extensions": {},
        }
    )


def _client(teleop_enabled: bool = True):
    from cloudrobo_r2c.client.session import R2CSession
    from cloudrobo_r2c.sync_client import SyncRobotClient
    from cloudrobo_r2c.translators import ConfigurableDeviceTranslator

    adapter = _FakeDualArmAdapter()
    adapter.connect()
    translator = ConfigurableDeviceTranslator.from_config(TELEOP_CONFIG)
    session = R2CSession(
        transport=_FakeTransport(), client_id="test", project_id="p", device_id="d"
    )
    client = SyncRobotClient(
        session=session,
        hardware_adapter=adapter,
        translator=translator,
        target_fps=30,
        teleop_enabled=teleop_enabled,
    )
    return client, adapter, session


def _pose_of(adapter, side_index: int = 0) -> List[float]:
    return list(adapter.get_observation()["ee_poses_data"]["pose"][side_index])


def test_inference_actions_ignored_while_teleop_running():
    client, adapter, _ = _client()
    client._on_teleop_frame(
        TeleopFrame.from_dict(
            {"timestamp": 1, "session_id": "s-1", "start": {}, "input_mode": "vr"}
        )
    )
    assert client._teleop_session_state() == "running"

    client._enqueue_action_chunk(_actions_chunk())
    # 策略动作既不执行也不缓存
    assert client._action_queue.qsize() == 0
    assert client._teleop_dropped_inference == 1


def test_inference_actions_ignored_while_teleop_paused():
    # 设计 §3.3.1.2：PAUSED 时两路都不执行——策略动作也不消费（整体
    # 保持位姿），避免"暂停遥操但策略继续动"。
    client, adapter, _ = _client()
    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 1, "session_id": "s-1", "start": {}})
    )
    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 2, "session_id": "s-1", "pause": {}})
    )
    assert client._teleop_session_state() == "paused"

    client._enqueue_action_chunk(_actions_chunk())
    assert client._action_queue.qsize() == 0
    assert client._teleop_dropped_inference == 1

    # finish 回 IDLE 后策略动作恢复消费
    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 3, "session_id": "s-1", "finish": {}})
    )
    client._enqueue_action_chunk(_actions_chunk())
    assert client._action_queue.qsize() == 2


def test_teleop_action_executes_only_when_running_with_matching_session():
    client, adapter, _ = _client()
    frame = TeleopFrame.from_dict(
        {
            "timestamp": 2,
            "session_id": "s-1",
            "end_effector_poses": {"names": ["left"], "pose": [LEFT_POSE]},
            "end_effector_states": {"names": ["left"], "position": [0.3]},
        }
    )
    before = _pose_of(adapter)
    # 未 start：动作帧丢弃
    client._on_teleop_frame(frame)
    assert adapter.get_observation()["ee_poses_data"]["pose"][0] == pytest.approx(before)
    assert client._teleop_dropped_actions == 1
    assert adapter.sent == []

    # start 后同 session_id：执行
    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 1, "session_id": "s-1", "start": {}})
    )
    client._on_teleop_frame(frame)
    assert _pose_of(adapter) == pytest.approx(LEFT_POSE)
    # 遥操触发值直传设备
    assert adapter.get_observation()["gripper_positions"][0] == pytest.approx(0.3)

    # session_id 不匹配：丢弃
    other = TeleopFrame.from_dict(
        {
            "timestamp": 3,
            "session_id": "s-2",
            "end_effector_poses": {"names": ["left"], "pose": [RIGHT_POSE]},
        }
    )
    client._on_teleop_frame(other)
    assert _pose_of(adapter) == pytest.approx(LEFT_POSE)
    assert client._teleop_dropped_actions == 2


def test_teleop_single_side_frame_keeps_other_side():
    """只握左手：左侧更新，右侧位姿/夹爪与全部关节保持当前值。"""
    client, adapter, _ = _client()
    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 1, "session_id": "s-1", "start": {}})
    )
    before = adapter.get_observation()

    client._on_teleop_frame(
        TeleopFrame.from_dict(
            {
                "timestamp": 2,
                "session_id": "s-1",
                "end_effector_poses": {"names": ["left"], "pose": [LEFT_POSE]},
                "end_effector_states": {"names": ["left"], "position": [0.35]},
            }
        )
    )

    assert adapter.sent == [
        {"left_pose_cmd_ee": pytest.approx(LEFT_POSE), "left_gripper": pytest.approx(0.35)}
    ]
    obs = adapter.get_observation()
    assert obs["ee_poses_data"]["pose"][0] == pytest.approx(LEFT_POSE)
    assert obs["gripper_positions"][0] == pytest.approx(0.35)
    assert obs["ee_poses_data"]["pose"][1] == pytest.approx(before["ee_poses_data"]["pose"][1])
    assert obs["gripper_positions"][1] == pytest.approx(before["gripper_positions"][1])
    assert obs["joint_positions"] == pytest.approx(before["joint_positions"])


def test_pause_stops_and_finish_returns_to_idle():
    client, adapter, _ = _client()
    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 1, "session_id": "s-1", "start": {}})
    )
    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 2, "session_id": "s-1", "pause": {}})
    )
    assert client._teleop_session_state() == "paused"

    # PAUSED：动作帧不执行
    client._on_teleop_frame(
        TeleopFrame.from_dict(
            {
                "timestamp": 3,
                "session_id": "s-1",
                "end_effector_poses": {"names": ["right"], "pose": [RIGHT_POSE]},
            }
        )
    )
    assert _pose_of(adapter, 1) != pytest.approx(RIGHT_POSE)

    # resume 回到 RUNNING
    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 4, "session_id": "s-1", "resume": {}})
    )
    assert client._teleop_session_state() == "running"

    # finish：回 IDLE，策略动作恢复消费
    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 5, "session_id": "s-1", "finish": {}})
    )
    assert client._teleop_session_state() == "idle"
    client._enqueue_action_chunk(_actions_chunk())
    assert client._action_queue.qsize() == 2


def test_teleop_disabled_does_not_subscribe():
    client, _, session = _client(teleop_enabled=False)
    client.start()
    try:
        topics = [topic for topic, _ in session.transport.subscriptions]
        assert "p/d/teleop/actions" not in topics
        assert "p/d/inference/actions" in topics
    finally:
        client.stop()


def test_duplicate_start_rejected_keeps_current_session():
    # 设计 §3.3.1.2：start 仅在 IDLE 有效；重复 start 拒绝并告警，
    # 保留当前会话（不覆盖 session_id）。
    client, adapter, _ = _client()
    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 1, "session_id": "s-1", "start": {}})
    )
    assert client._teleop_session_state() == "running"

    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 2, "session_id": "s-2", "start": {}})
    )
    assert client._teleop_session_state() == "running"
    assert client._teleop_session_id == "s-1"

    # 原会话动作帧仍执行；新会话动作帧丢弃
    client._on_teleop_frame(
        TeleopFrame.from_dict(
            {
                "timestamp": 3,
                "session_id": "s-1",
                "end_effector_poses": {"names": ["left"], "pose": [LEFT_POSE]},
            }
        )
    )
    assert _pose_of(adapter) == pytest.approx(LEFT_POSE)
    client._on_teleop_frame(
        TeleopFrame.from_dict(
            {
                "timestamp": 4,
                "session_id": "s-2",
                "end_effector_poses": {"names": ["left"], "pose": [RIGHT_POSE]},
            }
        )
    )
    assert _pose_of(adapter) == pytest.approx(LEFT_POSE)


def test_action_frame_without_session_id_dropped():
    # 设计 §3.3.1.2：动作帧必须携带与当前会话一致的 session_id；
    # 空 session_id 视为不匹配，丢弃。
    client, adapter, _ = _client()
    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 1, "session_id": "s-1", "start": {}})
    )
    before = _pose_of(adapter)
    client._on_teleop_frame(
        TeleopFrame.from_dict(
            {
                "timestamp": 2,
                "end_effector_poses": {"names": ["left"], "pose": [LEFT_POSE]},
            }
        )
    )
    assert _pose_of(adapter) == pytest.approx(before)
    assert client._teleop_dropped_actions == 1


def test_invalid_transitions_ignored_with_warning(caplog):
    # 设计 §3.3.1.2：非法转移（未会话 resume、RUNNING 态 resume、IDLE 态
    # finish）忽略并告警，状态保持不变；RUNNING 态 finish 是合法转移。
    client, _, _ = _client()
    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 1, "session_id": "s-1", "resume": {}})
    )
    assert client._teleop_session_state() == "idle"

    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 2, "session_id": "s-1", "start": {}})
    )
    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 3, "session_id": "s-1", "resume": {}})
    )
    assert client._teleop_session_state() == "running"

    # RUNNING 态 finish 合法：回 IDLE
    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 4, "session_id": "s-1", "finish": {}})
    )
    assert client._teleop_session_state() == "idle"

    # IDLE 态 finish 非法：拒绝并告警
    client._on_teleop_frame(
        TeleopFrame.from_dict({"timestamp": 5, "session_id": "s-1", "finish": {}})
    )
    assert client._teleop_session_state() == "idle"

    rejected = [r for r in caplog.records if "rejected" in r.getMessage()]
    assert len(rejected) >= 3


def test_teleop_enabled_subscribes_topic():
    client, _, session = _client()
    client.start()
    try:
        topics = [topic for topic, _ in session.transport.subscriptions]
        assert "p/d/teleop/actions" in topics
    finally:
        client.stop()
