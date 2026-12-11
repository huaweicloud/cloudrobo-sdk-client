"""Field-number tests for current_state.proto.

current_states 采用合并格式：`location`（field 3）承载
"当前朝向;当前地理位置"（如 "270;上海世博展览馆"，中间用分号隔开），
无独立 orientation 字段；`joint_states`/`end_effector_states`/
`end_effector_poses` 沿用 4/5/6。两端（发布与解析）须使用同一份 proto；
本测试锁定该编号约定。
"""

from __future__ import annotations

import pytest
from cloudrobo_r2c.common.models import RunTimeMessage

try:
    from cloudrobo_r2c.common.models.generated import current_state_pb2  # type: ignore

    _PB2_OK = current_state_pb2 is not None
except Exception:  # pragma: no cover - pb2 not built yet
    _PB2_OK = False

pytestmark = pytest.mark.skipif(not _PB2_OK, reason="current_state_pb2 not generated")

LEFT_POSE = [0.42, 0.33, 1.07, 0.24, 0.75, -0.57, 0.24]
RIGHT_POSE = [0.44, -0.33, 1.02, -0.61, -0.19, -0.46, 0.62]


def test_current_state_field_numbers_location_combined():
    numbers = {f.name: f.number for f in current_state_pb2.CurrentState.DESCRIPTOR.fields}
    assert numbers["source"] == 1
    assert numbers["timestamp"] == 2
    # location（"朝向;位置" 合并格式）恢复 field 3，其余字段不重排
    assert numbers["location"] == 3
    assert numbers["joint_states"] == 4
    assert numbers["end_effector_states"] == 5
    assert numbers["end_effector_poses"] == 6
    # 合并格式下无独立 orientation 字段
    assert "orientation" not in numbers


def test_runtime_message_roundtrip_keeps_end_effector_poses():
    message = RunTimeMessage(
        timestamp=1,
        location="270;上海世博展览馆",
        end_effector_poses={
            "names": ["left", "right"],
            "pose": [LEFT_POSE, RIGHT_POSE],
        },
    )
    payload = message.to_protobuf().SerializeToString()
    back = RunTimeMessage.from_protobuf(payload)
    assert back.location == "270;上海世博展览馆"
    assert list(back.end_effector_poses.names) == ["left", "right"]
    assert list(back.end_effector_poses.pose[0]) == pytest.approx(LEFT_POSE)
    assert list(back.end_effector_poses.pose[1]) == pytest.approx(RIGHT_POSE)


def test_state_current_frame_carries_end_effector_poses_end_to_end():
    """适配器 get_runtime 帧（dict 形态）→ RunTimeMessage → protobuf → 解析，末端仍在。"""
    frame = {
        "timestamp": 1,
        "location": "广东深圳坂田基地E3实验室",
        "joint_states": {
            "type": ["J1", "J2"],
            "names": ["left_gripper", "right_gripper"],
            "position": [0.2, 0.8],
            "velocity": [],
            "torque": [],
        },
        "end_effector_poses": {
            "names": ["left", "right"],
            "pose": [LEFT_POSE, RIGHT_POSE],
        },
    }
    message = RunTimeMessage.from_dict(frame)
    back = RunTimeMessage.from_protobuf(message.to_protobuf().SerializeToString())
    assert list(back.end_effector_poses.names) == ["left", "right"]
    assert len(back.end_effector_poses.pose) == 2
    assert list(back.end_effector_poses.pose[1]) == pytest.approx(RIGHT_POSE)
