"""Q25 (UDP) send_action：急停优先，gait/height 使用原值。"""

from unittest.mock import MagicMock

import pytest
from cloudrobo_r2c.robots.q25.q25_hardware_adapter import Q25HardwareAdapter


def _send(command, posture="standing", height=1, gait="walk"):
    adapter = Q25HardwareAdapter({"camera_enabled": False})
    adapter._connected = True
    adapter._client = MagicMock()
    adapter._current_posture = posture
    adapter._current_height = height
    adapter._last_gait = gait
    adapter.send_action(command)
    calls = [(c[0], *c[1]) for c in adapter._client.method_calls if "axis" not in c[0]]
    return calls, adapter


@pytest.mark.parametrize("stop", [1, 1.0, True, 0.6])
@pytest.mark.parametrize(
    "other",
    [{}, {"height": 2}, {"stand": 1.0}, {"stand": 1.0, "height": 2.0}, {"gait": 1, "lie": 1}],
)
def test_emergency_stop_is_never_masked(stop, other):
    calls, _ = _send({"emergency_stop": stop, **other})
    assert calls == [("send_emergency_stop",)]


def test_low_probability_emergency_stop_does_not_trigger():
    calls, _ = _send({"stand": 0.8, "lie": 0.05, "emergency_stop": 0.1}, posture="lying")
    assert calls == [("send_stand",)]


def test_dominant_probability_below_half_still_triggers():
    calls, _ = _send({"stand": 0.3, "lie": 0.3, "emergency_stop": 0.4})
    assert calls == [("send_emergency_stop",)]


@pytest.mark.parametrize("height", [0, 1, 2, 2.0])
def test_height_value_is_sent_as_is(height):
    calls, adapter = _send({"height": height}, height=1 if height != 1 else 0)
    assert calls == [("send_height_control", int(height))]
    assert adapter._current_height == int(height)


@pytest.mark.parametrize("height", [None, 4, -1, 0.4, "x", True])
def test_missing_or_invalid_height_changes_nothing(height):
    assert _send({"height": height, "stand": 1}, height=2)[0] == []


@pytest.mark.parametrize(
    "gait, call", [(0, "send_gait_walk"), (1, "send_gait_run"), ("run", "send_gait_run")]
)
def test_gait_value_is_used_as_is(gait, call):
    assert _send({"gait": gait}, gait="unknown")[0] == [(call,)]


def test_axis_only_command_sends_no_posture_gait_or_height():
    calls, adapter = _send({"left_y": 500}, height=2, gait="unknown")
    assert calls == []
    assert adapter._current_left_y == 500


def test_stand_is_not_masked_by_height():
    assert _send({"stand": 1.0, "height": 2.0}, posture="lying")[0] == [("send_stand",)]


def test_stand_and_lie_are_exclusive():
    assert _send({"stand": 0.6, "lie": 0.9})[0] == [("send_lie",)]
