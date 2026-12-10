"""LingLong r06 cloud config: grippers are mapped to [-1, 1] through transforms.

r06 returns gripper columns in 0..1; the robot side expects [-1, 1]
(2*clip(g, 0, 1) - 1). The config applies the mapping with built-in
transforms and writes the result into ``end_effector_states`` by name.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest
import yaml

_PKG_ROOT = Path(__file__).resolve().parents[1]
_SRC = _PKG_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
sys.meta_path = [f for f in sys.meta_path if "editable" not in type(f).__name__.lower()]

from cloudrobo_r2c.inference.r2c_config_normalizer import normalize_config  # noqa: E402
from cloudrobo_r2c.translators.device_translator import ConfigurableDeviceTranslator  # noqa: E402
from cloudrobo_r2c.translators.model_translator import ConfigurableModelTranslator  # noqa: E402

CONFIG = _PKG_ROOT / "examples" / "linglong" / "config" / "r2c_config_wam_linglong_r06.yaml"
ROBOT_CONFIG = _PKG_ROOT / "examples" / "linglong" / "config" / "robot_config.yaml"


def _translator():
    cloud = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    route = normalize_config(cloud, host_url="http://127.0.0.1:8000").routes[0]
    return ConfigurableModelTranslator(
        {
            "r2c_to_model": {"mappings": route.r2c_to_model},
            "model_to_r2c": {"mappings": route.model_to_r2c},
        }
    )


def _reply(left_values, right_values):
    actions = [[0.1] * 20 for _ in range(32)]
    for row, left, right in zip(actions, left_values, right_values):
        row[7] = left
        row[15] = right
    return {"actions": actions, "action_shape": [32, 20]}


def test_gripper_values_are_mapped_to_minus_one_plus_one():
    inputs = [0.0, 1.0, 0.5, 1.5, -0.2, 0.25]
    expected = [2 * min(max(g, 0.0), 1.0) - 1 for g in inputs]
    result = _translator().model_output_to_r2c(_reply(inputs, inputs))
    ee = result.end_effector_states
    assert ee.names == ["left_gripper", "right_gripper"]
    positions = np.asarray(ee.position)
    assert positions.shape == (32, 2)
    assert positions[: len(inputs), 0].tolist() == pytest.approx(expected)
    assert positions[: len(inputs), 1].tolist() == pytest.approx(expected)
    assert -1.0 <= positions.min() and positions.max() <= 1.0


def test_robot_side_reads_grippers_by_name_with_mapped_range():
    result = _translator().model_output_to_r2c(_reply([1.0], [0.0]))
    robot_cfg = yaml.safe_load(ROBOT_CONFIG.read_text(encoding="utf-8"))
    device = ConfigurableDeviceTranslator(robot_cfg)
    step = {
        "joint_states": {
            "names": result.joint_states.names,
            "position": list(result.joint_states.position[0]),
        },
        "end_effector_states": {
            "names": result.end_effector_states.names,
            "position": list(np.asarray(result.end_effector_states.position)[0]),
        },
    }
    cmd = device.r2c_to_device(step)
    assert cmd["left_gripper"] == pytest.approx(1.0)
    assert cmd["right_gripper"] == pytest.approx(-1.0)
