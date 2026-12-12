"""LingLoong adapter: xyz+quaternion end-effector poses (observation and action)."""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

_PKG_ROOT = Path(__file__).resolve().parents[1]
_SRC = _PKG_ROOT / "src"
_ADAPTER_DIR = _PKG_ROOT / "examples" / "lingloong" / "robot"
for path in (_SRC, _ADAPTER_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
sys.meta_path = [f for f in sys.meta_path if "editable" not in type(f).__name__.lower()]

import lingloong_adapter as la  # noqa: E402


@pytest.mark.parametrize(
    "xyzrpy",
    [
        [0.1, -0.2, 0.3, 0.0, 0.0, 0.0],
        [0.5, 0.1, 0.2, 1.2, -0.4, 2.7],
        [-0.3, 0.4, 0.6, -2.9, 0.7, -1.1],
    ],
)
def test_xyzrpy_quaternion_roundtrip(xyzrpy):
    pose7 = la._xyzrpy_to_pose7(xyzrpy)
    assert len(pose7) == 7
    back = la._pose7_to_xyzrpy(pose7)
    assert back == pytest.approx(xyzrpy, abs=1e-9)


def test_observation_contains_quaternion_poses():
    adapter = la.LingLoongMockAdapter({"chassis": {"enabled": True}})
    adapter.connect()
    observation = adapter.get_observation()
    poses = observation["end_effector_poses"]
    assert poses["names"] == ["left_ee", "right_ee", "waist_ee", "left_ee_quat", "right_ee_quat"]
    assert [len(p) for p in poses["pose"]] == [6, 6, 6, 7, 7]
    for six, seven in ((poses["pose"][0], poses["pose"][3]), (poses["pose"][1], poses["pose"][4])):
        assert seven[:3] == pytest.approx(six[:3])
        assert la._pose7_to_xyzrpy(seven) == pytest.approx(six, abs=1e-9)
    adapter.disconnect()


def test_send_action_accepts_quaternion_pose():
    adapter = la.LingLoongMockAdapter({"chassis": {"enabled": True}})
    adapter.connect()
    target = [0.4, -0.1, 0.3, 0.0, 0.0, math.sin(0.6), math.cos(0.6)]  # ~72 deg yaw
    normalised = la._eef_pose7(target, "left_eef_quat")
    adapter.send_action({"left_eef_quat": target})
    xyzrpy = la._pose7_to_xyzrpy(normalised)
    assert adapter._mock_ctrl.arm_pos_exp_l == pytest.approx(xyzrpy[:3])
    assert adapter._mock_ctrl.arm_att_exp_l == pytest.approx(xyzrpy[3:6])
    adapter.disconnect()


def test_send_action_rejects_mixed_pose_representations():
    adapter = la.LingLoongMockAdapter({"chassis": {"enabled": True}})
    adapter.connect()
    with pytest.raises(ValueError, match="6-DoF xyzrpy and 7-DoF"):
        adapter.send_action(
            {
                "left_eef": [0.4, -0.1, 0.3, 0.0, 0.0, 0.0],
                "left_eef_quat": [0.4, -0.1, 0.3, 0.0, 0.0, 0.0, 1.0],
            }
        )
    with pytest.raises(ValueError, match="joint and end-effector"):
        adapter.send_action(
            {
                "left_joints": [0.0] * 7,
                "left_eef_quat": [0.4, -0.1, 0.3, 0.0, 0.0, 0.0, 1.0],
            }
        )
    adapter.disconnect()


def test_quaternion_pose_requires_seven_values():
    with pytest.raises(ValueError, match="needs 7 values"):
        la._eef_pose7([0.4, -0.1, 0.3, 0.0, 0.0, 1.0], "left_eef_quat")
