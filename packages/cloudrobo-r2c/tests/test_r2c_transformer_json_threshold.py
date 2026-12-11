"""Unit tests for the json_loads and threshold_binary value transformers and the JSON payload codec."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

_PKG_ROOT = Path(__file__).resolve().parents[1]
_SRC = _PKG_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
sys.meta_path = [f for f in sys.meta_path if "editable" not in type(f).__name__.lower()]

from cloudrobo_r2c.core.transformers import (  # noqa: E402
    JsonLoadsTransformer,
    ThresholdBinaryTransformer,
    json_pack,
    json_unpack,
)


def test_json_loads_parses_string_and_bytes():
    transformer = JsonLoadsTransformer()
    assert transformer.transform('{"a": 1}') == {"a": 1}
    assert transformer.transform(b"[1, 2]") == [1, 2]


def test_json_loads_rejects_non_string():
    with pytest.raises(TypeError, match="json_loads"):
        JsonLoadsTransformer().transform({"a": 1})


def test_json_pack_returns_json_text_not_bytes():
    """json_pack 输出 JSON 文本（str）：走 WebSocket 文本帧，json_unpack 直接可解。"""
    packed = json_pack({"q": [1, 2], "name": "左臂"})

    assert isinstance(packed, str)
    assert json_unpack(packed) == {"q": [1, 2], "name": "左臂"}


def test_json_pack_keeps_numpy_awareness_as_text():
    packed = json_pack({"qpos": np.array([1.5, 2.5], dtype=np.float32), "gain": np.float64(0.5)})

    back = json_unpack(packed)
    assert isinstance(back["qpos"], np.ndarray)
    assert back["qpos"].dtype == np.float32
    assert back["qpos"].tolist() == [1.5, 2.5]
    assert isinstance(back["gain"], np.float64)
    assert float(back["gain"]) == 0.5


def test_threshold_binary_scalar():
    transformer = ThresholdBinaryTransformer()
    config = {"threshold": 0.5, "high": 1.0, "low": 0.0}
    assert transformer.transform(0.4, config) == 0.0
    assert transformer.transform(0.5, config) == 1.0
    assert transformer.transform(0.9, config) == 1.0


def test_threshold_binary_list_and_ndarray():
    transformer = ThresholdBinaryTransformer()
    config = {"threshold": 0.5}
    assert transformer.transform([0.1, 0.5, 0.9], config) == [0.0, 1.0, 1.0]
    result = transformer.transform(np.array([0.1, 0.5, 0.9]), config)
    assert isinstance(result, np.ndarray)
    assert result.tolist() == [0.0, 1.0, 1.0]


def test_threshold_binary_validates_config():
    with pytest.raises(ValueError, match="mapping"):
        ThresholdBinaryTransformer.validate_config([0.5])
    ThresholdBinaryTransformer.validate_config({"threshold": 0.5, "high": 1.0, "low": 0.0})
