"""LingLoong r06 cloud/robot config: gripper range handling and intrinsics.

- Observations and the model reply keep grippers in 0..1 (the running r06
  service validates state grippers in 0..1 and already returns 0..1 actions);
  the robot binarises at the configured threshold (0.6, field-tuned) before
  dispatch.
- Observations carry the three-camera intrinsics as separate extension
  sub-items (``intrinsics_<cam>_<field>``: numeric arrays and strings) and the
  cloud config assembles them into the request ``calibrations``.
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

import numpy as np
import pytest
import yaml

pytest.importorskip("PIL", reason="JPEG construction needs Pillow")

_PKG_ROOT = Path(__file__).resolve().parents[1]
_SRC = _PKG_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
sys.meta_path = [f for f in sys.meta_path if "editable" not in type(f).__name__.lower()]

from cloudrobo_r2c.common.models import Observations  # noqa: E402
from cloudrobo_r2c.common.models.wrappers.common import ExtensionValue  # noqa: E402
from cloudrobo_r2c.inference.r2c_config_normalizer import normalize_config  # noqa: E402
from cloudrobo_r2c.translators.device_translator import ConfigurableDeviceTranslator  # noqa: E402
from cloudrobo_r2c.translators.model_translator import ConfigurableModelTranslator  # noqa: E402

CONFIG = _PKG_ROOT / "examples" / "lingloong" / "config" / "r2c_config_wam_lingloong_r06.yaml"
ROBOT_CONFIG = _PKG_ROOT / "examples" / "lingloong" / "config" / "robot_config.yaml"
INSTRUCTION = "pick the NONGFU SPRING with your left hand"

INTRINSICS = {
    "cam_high": {
        "K": [
            [581.1247100830078, 0.0, 475.2826614379883],
            [0.0, 580.4024362564087, 367.768271446228],
            [0.0, 0.0, 1.0],
        ],
        "hw": [720, 960],
        "model": "inverse_brown_conrady",
        "distortion": [
            -0.056186676025390625,
            0.06077481061220169,
            -0.0009594509028829634,
            0.0006572755519300699,
            -0.01954442635178566,
        ],
        "provenance": "test head_rgb",
    },
    "cam_left_wrist": {
        "K": [
            [505.50669882895, 0.0, 480.25455547565],
            [0.0, 505.5353514777, 268.05699566265],
            [0.0, 0.0, 1.0],
        ],
        "hw": [540, 960],
        "model": "brown_conrady",
        "distortion": [
            2.3067215585,
            0.9528580757,
            4.57054e-05,
            -1.23375e-05,
            0.0401133077,
            2.6998410121,
            1.7653735436,
            0.2416554916,
        ],
        "provenance": "test wrist_left",
    },
    "cam_right_wrist": {
        "K": [
            [507.7679719476, 0.0, 479.12325626205],
            [0.0, 507.7759789987, 267.6885984297],
            [0.0, 0.0, 1.0],
        ],
        "hw": [540, 960],
        "model": "brown_conrady",
        "distortion": [
            1.8654543965,
            0.5939576422,
            7.78683e-05,
            5.7787e-06,
            0.0180443821,
            2.2614625445,
            1.2262805512,
            0.1282379322,
        ],
        "provenance": "test wrist_right",
    },
}


def _jpeg() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.fromarray(np.zeros((720, 960, 3), dtype=np.uint8)).save(buffer, format="JPEG")
    return buffer.getvalue()


def _intrinsics_extensions() -> dict:
    """One extension per camera field: K/hw/distortion as arrays, text as STRING."""
    extensions = {}
    for cam, fields in INTRINSICS.items():
        tag = cam.lower()
        extensions[f"intrinsics_{tag}_K"] = ExtensionValue.from_ndarray(
            np.asarray(fields["K"], dtype=np.float64)
        )
        extensions[f"intrinsics_{tag}_hw"] = ExtensionValue.from_ndarray(
            np.asarray(fields["hw"], dtype=np.int32)
        )
        extensions[f"intrinsics_{tag}_model"] = ExtensionValue.from_string(fields["model"])
        extensions[f"intrinsics_{tag}_distortion"] = ExtensionValue.from_ndarray(
            np.asarray(fields["distortion"], dtype=np.float64)
        )
        extensions[f"intrinsics_{tag}_provenance"] = ExtensionValue.from_string(
            fields["provenance"]
        )
    return extensions


def _observation(grippers=(0.2, 0.8), *, intrinsics=True) -> Observations:
    frame = _jpeg()
    extensions = {
        "chassis": ExtensionValue.from_ndarray(np.array([0.1, -0.03, 0.9], dtype=np.float32))
    }
    if intrinsics:
        extensions.update(_intrinsics_extensions())
    return Observations.from_dict(
        {
            "timestamp": 1765060000000,
            "task": INSTRUCTION,
            "id": 7,
            "images": {
                "color": {"front": frame, "left_wrist": frame, "right_wrist": frame},
                "depth": {},
            },
            "joint_states": {
                "names": [f"left_arm_j{i}" for i in range(1, 8)]
                + [f"right_arm_j{i}" for i in range(1, 8)]
                + [f"waist_j{i}" for i in range(1, 5)]
                + ["head_j1", "head_j2"],
                "position": [0.1 * i for i in range(20)],
            },
            "end_effector_states": {
                "names": ["left_gripper", "right_gripper"],
                "position": list(grippers),
            },
            "extensions": extensions,
        }
    )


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


def test_state_grippers_are_forwarded_in_unit_range():
    """The running r06 service validates state grippers in 0..1 (it applies 2g-1)."""
    request = _translator().r2c_to_model_input(_observation(grippers=(0.2, 0.8)))
    assert request["state"][7] == pytest.approx(0.2)
    assert request["state"][15] == pytest.approx(0.8)


def test_reply_grippers_are_forwarded_unchanged():
    """The service already returns grippers in 0..1; only the robot binarises them."""
    inputs = [0.0, 1.0, 0.5, 0.25, 0.75, 1.0]
    result = _translator().model_output_to_r2c(_reply(inputs, inputs))
    ee = result.end_effector_states
    assert ee.names == ["left_gripper", "right_gripper"]
    positions = np.asarray(ee.position)
    assert positions.shape == (32, 2)
    assert positions[: len(inputs), 0].tolist() == pytest.approx(inputs)
    assert positions[: len(inputs), 1].tolist() == pytest.approx(inputs)
    assert 0.0 <= positions.min() and positions.max() <= 1.0


def test_intrinsics_subitems_are_assembled_into_calibrations():
    request = _translator().r2c_to_model_input(_observation())
    calibrations = request["calibrations"]
    assert set(calibrations) == {"cam_high", "cam_left_wrist", "cam_right_wrist"}
    for cam, fields in INTRINSICS.items():
        assembled = calibrations[cam]
        assert np.allclose(np.asarray(assembled["K"]), np.asarray(fields["K"]))
        assert assembled["hw"] == fields["hw"]
        assert assembled["model"] == fields["model"]
        assert assembled["distortion"] == pytest.approx(fields["distortion"])
        assert assembled["provenance"] == fields["provenance"]
    assert calibrations["cam_high"]["model"] == "inverse_brown_conrady"
    assert len(calibrations["cam_left_wrist"]["distortion"]) == 8


def test_missing_intrinsics_subitem_is_reported():
    observation = _observation()
    del observation.extensions["intrinsics_cam_high_K"]
    with pytest.raises(KeyError, match="intrinsics_cam_high_K"):
        _translator().r2c_to_model_input(observation)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0.0, 0.0), (0.4, 0.0), (0.5, 0.0), (0.6, 1.0), (0.75, 1.0), (1.0, 1.0)],
)
def test_robot_side_binarises_grippers_at_configured_threshold(value, expected):
    """The model reply is already 0..1; the robot binarises at the configured threshold."""
    result = _translator().model_output_to_r2c(_reply([value], [value]))
    robot_cfg = yaml.safe_load(ROBOT_CONFIG.read_text(encoding="utf-8"))
    for mapping in robot_cfg["r2c_to_device"]["mappings"]:
        if mapping["target"] in ("left_gripper", "right_gripper"):
            assert mapping["transforms"][0]["threshold_binary"]["threshold"] == pytest.approx(0.6)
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
    assert cmd["left_gripper"] == pytest.approx(expected)
    assert cmd["right_gripper"] == pytest.approx(expected)
