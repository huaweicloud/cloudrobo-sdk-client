"""Failure-hint tests for the device-side translator.

The three directions (``device_to_r2c`` / ``r2c_to_device`` / ``teleop_to_device``)
share one rule engine, so their failures must name the direction. A mapping
failure keeps the rule-level detail from ``ConfigDrivenMapper`` (reason, rule,
model-output keys / source value), and building the ``Observations`` model says
what to check.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import numpy as np
import pytest

_PKG_ROOT = Path(__file__).resolve().parents[1]
_SRC = _PKG_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
sys.meta_path = [f for f in sys.meta_path if "editable" not in type(f).__name__.lower()]

from cloudrobo_r2c.translators.device_translator import (  # noqa: E402
    ConfigurableDeviceTranslator,
)


def _translator(**sections):
    return ConfigurableDeviceTranslator({"translator": {"type": "configurable"}, **sections})


def _rules(section, rules):
    return {section: {"mappings": rules}}


# ---------------------------------------------------------------------------
# Direction label on mapping failures
# ---------------------------------------------------------------------------


def test_r2c_to_device_failure_names_the_direction_and_output_keys():
    translator = _translator(
        **_rules("r2c_to_device", [{"target": "left_joints", "source": "joint_states.positions"}])
    )

    with pytest.raises(ValueError) as excinfo:
        translator.r2c_to_device({"joint_states": {"names": ["a"], "position": [0.1]}})

    message = str(excinfo.value)
    assert "Failed to map the payload (r2c_to_device)" in message
    assert "Missing required source field 'joint_states.positions'" in message
    assert "the model output keys are ['joint_states']" in message
    assert "breaks at 'joint_states'" in message
    assert "'names', 'position'" in message


def test_teleop_to_device_failure_names_the_direction():
    translator = _translator(
        **_rules(
            "teleop_to_device",
            [{"target": "left_pose", "source": "end_effector_poses.left.pose"}],
        )
    )

    with pytest.raises(ValueError) as excinfo:
        translator.teleop_to_device({"timestamp": 1, "session_id": "s"})

    assert "Failed to map the payload (teleop_to_device)" in str(excinfo.value)


def test_device_to_r2c_failure_names_the_direction_and_source_value():
    translator = _translator(
        **_rules(
            "device_to_r2c",
            [
                {
                    "target_key": "extensions.chassis",
                    "source_path": "chassis",
                    "slice_start": 0,
                    "slice_end": 1,
                    "extension": {"dtype": "FLOAT32", "shape": [2]},
                }
            ],
        )
    )

    with pytest.raises(ValueError) as excinfo:
        translator.device_to_r2c({"chassis": np.array([1.0, 0.1, 0.9], dtype=np.float32)})

    message = str(excinfo.value)
    assert "Failed to map the payload (device_to_r2c)" in message
    assert "the source value is ndarray(shape=(3,), dtype=float32)" in message


# ---------------------------------------------------------------------------
# Building the Observations model
# ---------------------------------------------------------------------------


def test_building_observations_failure_says_what_failed():
    # A non-list mapped into joint_states.names passes the completeness check
    # (the source exists) and only fails when Observations validates it.
    translator = _translator(
        **_rules(
            "device_to_r2c", [{"target_key": "joint_states.names", "source_path": "raw_names"}]
        )
    )

    with pytest.raises(ValueError) as excinfo:
        translator.device_to_r2c({"raw_names": "oops"})

    assert "Failed to build the R2C observation from the mapped device data" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Readability of the existing warnings
# ---------------------------------------------------------------------------


def test_names_values_length_mismatch_warns(caplog):
    translator = _translator(
        **_rules(
            "teleop_to_device",
            [{"target": "x", "source": "end_effector_poses.left.pose", "required": False}],
        )
    )

    with caplog.at_level(logging.WARNING):
        translator.teleop_to_device(
            {
                "timestamp": 1,
                "end_effector_poses": {"names": ["left", "right"], "pose": [[0.1] * 7]},
            }
        )

    assert any("2 names but 1 values" in record.getMessage() for record in caplog.records)


def test_incomplete_observation_marks_optional_sources(caplog):
    translator = _translator(
        **_rules(
            "device_to_r2c",
            [
                {"target_key": "joint_states.names", "source_path": "missing_names"},
                {"target_key": "extra.value", "source_path": "maybe", "required": False},
            ],
        )
    )

    with caplog.at_level(logging.WARNING):
        result = translator.device_to_r2c({"maybe": None})

    assert result is None  # required source missing -> skip this tick
    warning = next(
        record.getMessage()
        for record in caplog.records
        if "Observation incomplete" in record.getMessage()
    )
    assert "missing_names" in warning
    assert "maybe (None) (optional)" in warning
    # 缺失的 required source 给出观测当前层级（此处为顶层）的 key
    assert (
        "missing_names for target 'joint_states.names': "
        "the device observation keys are ['maybe']" in warning
    )


def test_incomplete_observation_reports_keys_at_the_level_that_stops(caplog):
    translator = _translator(
        **_rules(
            "device_to_r2c",
            [{"target_key": "joint_states.position", "source_path": "joint_states.sub.position"}],
        )
    )

    with caplog.at_level(logging.WARNING):
        result = translator.device_to_r2c({"joint_states": {"sub": {"other": 1}}})

    assert result is None
    warning = next(
        record.getMessage()
        for record in caplog.records
        if "Observation incomplete" in record.getMessage()
    )
    # 当前层级 = 点路径停止的那一层（joint_states.sub），不只给顶层 key
    assert "breaks at 'joint_states.sub'" in warning
    assert "whose keys are ['other']" in warning
    assert "the device observation keys are ['joint_states']" in warning
