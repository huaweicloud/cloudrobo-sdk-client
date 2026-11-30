"""Tests for Q25 (ROS2) adapter camera-streaming (ICameraFrameSource) support."""

from __future__ import annotations

import inspect

import numpy as np
import pytest

from cloudrobo_r2c.core.interfaces import ICameraFrameSource
from cloudrobo_r2c.robots import q25_hardware_adapter as q25_module
from cloudrobo_r2c.robots.q25_hardware_adapter import Q25HardwareAdapter


def _bgr_frame() -> np.ndarray:
    frame = np.zeros((8, 8, 3), dtype=np.uint8)
    frame[..., 0] = 30
    frame[..., 1] = 20
    frame[..., 2] = 10
    return frame


def make_adapter() -> Q25HardwareAdapter:
    adapter = Q25HardwareAdapter(config={})
    adapter._connected = True
    adapter._ros_node = None
    return adapter


def test_adapter_implements_camera_frame_source():
    adapter = make_adapter()

    assert isinstance(adapter, ICameraFrameSource)
    assert list(inspect.signature(adapter.get_latest_frame).parameters) == ["camera_id"]
    assert list(inspect.signature(adapter.get_latest_timestamp).parameters) == [
        "camera_id"
    ]


def test_camera_frame_callback_fills_slot():
    adapter = make_adapter()

    adapter._on_camera_frame(_bgr_frame(), 123.0)

    frame = adapter.get_latest_frame("front")
    assert frame is not None
    assert frame[0, 0].tolist() == [30, 20, 10]
    assert adapter.get_latest_timestamp("front") == 123.0


def test_returned_frame_is_a_copy():
    adapter = make_adapter()
    adapter._on_camera_frame(_bgr_frame(), 1.0)

    frame = adapter.get_latest_frame("front")
    frame[0, 0] = [0, 0, 0]

    assert adapter.get_latest_frame("front")[0, 0].tolist() == [30, 20, 10]


def test_blank_frame_is_ignored():
    adapter = make_adapter()

    adapter._on_camera_frame(np.zeros((8, 8, 3), dtype=np.uint8), 1.0)

    assert adapter.get_latest_frame("front") is None
    assert adapter.get_latest_timestamp("front") == 0.0


def test_unknown_camera_id_returns_none():
    adapter = make_adapter()
    adapter._on_camera_frame(_bgr_frame(), 1.0)

    assert adapter.get_latest_frame("wrist") is None


def test_disconnect_clears_slots():
    adapter = make_adapter()
    adapter._on_camera_frame(_bgr_frame(), 1.0)
    assert adapter.get_latest_frame("front") is not None

    adapter.disconnect()

    assert adapter.get_latest_frame("front") is None


def test_module_importable_without_rclpy():
    assert hasattr(q25_module, "Node")
    assert issubclass(q25_module._Q25RosNode, q25_module.Node)


def test_connect_requires_rclpy():
    if q25_module.rclpy is not None:
        pytest.skip("rclpy is installed")

    adapter = Q25HardwareAdapter(config={})

    with pytest.raises(ImportError):
        adapter.connect()