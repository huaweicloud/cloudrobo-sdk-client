"""Tests for the cloud adapter ``stop_condition`` (max_iter_num / max_run_time).

The main loop drains a queue of observations; these tests drive it with fake
adapters/sessions so no robot, service or Zenoh session is involved.
"""

from __future__ import annotations

import queue
import sys
import time
from pathlib import Path

import pytest

_PKG_ROOT = Path(__file__).resolve().parents[1]
_SRC = _PKG_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
sys.meta_path = [f for f in sys.meta_path if "editable" not in type(f).__name__.lower()]

from cloudrobo_r2c.inference.r2c_cloud_adapter import _drain_observation_queue  # noqa: E402
from cloudrobo_r2c.inference.stop_condition import StopCondition  # noqa: E402


class FakeObservation:
    def __init__(self, obs_id: int) -> None:
        self.id = obs_id


class FakeAdapter:
    def __init__(
        self,
        *,
        raise_on: int | None = None,
        error_on: int | None = None,
        interrupt_on_close: bool = False,
    ) -> None:
        self.count = 0
        self.closed = False
        self._raise_on = raise_on
        self._error_on = error_on
        self._interrupt_on_close = interrupt_on_close

    def on_observations_routed(self, observations) -> None:
        self.count += 1
        if self._raise_on is not None and self.count == self._raise_on:
            raise KeyboardInterrupt
        if self._error_on is not None and self.count == self._error_on:
            raise RuntimeError("boom")

    def close(self) -> None:
        if self._interrupt_on_close:
            raise KeyboardInterrupt
        self.closed = True


class FakeSession:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class InterruptingQueue:
    """Queue whose ``get`` raises ``KeyboardInterrupt`` (Ctrl+C while waiting)."""

    def get(self, timeout=None):
        raise KeyboardInterrupt


def _queue_with(count: int) -> "queue.Queue":
    q: "queue.Queue" = queue.Queue()
    for i in range(count):
        q.put(FakeObservation(i))
    return q


def test_from_cli_parses_both_keys():
    condition = StopCondition.from_cli('{"max_iter_num": 5, "max_run_time": 10}')
    assert condition.max_iter_num == 5
    assert condition.max_run_time == pytest.approx(10.0)
    assert condition.describe() == "max_iter_num=5, max_run_time=10.0s"


def test_from_cli_absent_flag_is_unlimited():
    condition = StopCondition.from_cli(None)
    assert condition.unlimited
    assert condition.describe() == "none"
    assert condition.stop_reason(1000, time.monotonic()) is None


def test_from_cli_rejects_invalid_json():
    with pytest.raises(ValueError, match="JSON object"):
        StopCondition.from_cli("{not json")


def test_from_cli_rejects_negative_or_bool_values():
    with pytest.raises(ValueError, match="max_iter_num"):
        StopCondition.from_cli('{"max_iter_num": -1}')
    with pytest.raises(ValueError, match="max_run_time"):
        StopCondition.from_cli('{"max_run_time": -0.5}')
    with pytest.raises(ValueError, match="max_iter_num"):
        StopCondition.from_cli('{"max_iter_num": true}')


def test_drain_stops_after_max_iter_num():
    adapter, session = FakeAdapter(), FakeSession()
    _drain_observation_queue(
        _queue_with(3), adapter, session, stop_condition=StopCondition(max_iter_num=2)
    )
    assert adapter.count == 2
    assert adapter.closed and session.closed


def test_drain_stops_on_max_run_time_when_idle():
    adapter, session = FakeAdapter(), FakeSession()
    started = time.monotonic()
    _drain_observation_queue(
        queue.Queue(), adapter, session, stop_condition=StopCondition(max_run_time=0.2)
    )
    elapsed = time.monotonic() - started
    assert adapter.count == 0
    assert elapsed < 3.0
    assert adapter.closed and session.closed


def test_drain_keyboard_interrupt_stops_loop():
    adapter, session = FakeAdapter(raise_on=2), FakeSession()
    _drain_observation_queue(_queue_with(3), adapter, session)
    assert adapter.count == 2
    assert adapter.closed and session.closed


def test_drain_ctrl_c_while_waiting_still_closes_adapter_and_session():
    """Ctrl+C 落在 obs_queue.get()：不让 KeyboardInterrupt 冒出，照常优雅关闭。"""
    adapter, session = FakeAdapter(), FakeSession()
    _drain_observation_queue(InterruptingQueue(), adapter, session)
    assert adapter.count == 0
    assert adapter.closed and session.closed


def test_drain_second_ctrl_c_during_shutdown_forces_exit(monkeypatch):
    """优雅关闭期间再次 Ctrl+C：放弃优雅退出并强制退出（不再关闭 session）。"""
    from cloudrobo_r2c.inference import r2c_cloud_adapter

    forced = []
    monkeypatch.setattr(r2c_cloud_adapter, "_force_exit", lambda: forced.append(True))
    adapter, session = FakeAdapter(interrupt_on_close=True), FakeSession()
    _drain_observation_queue(InterruptingQueue(), adapter, session)
    assert forced == [True]
    assert not session.closed


def test_force_exit_flushes_logs_then_exits_with_sigint_status(monkeypatch):
    import os

    from cloudrobo_r2c.inference import r2c_cloud_adapter

    calls = []
    monkeypatch.setattr(r2c_cloud_adapter.logging, "shutdown", lambda: calls.append("shutdown"))
    monkeypatch.setattr(os, "_exit", lambda code: calls.append(code))
    r2c_cloud_adapter._force_exit()
    assert calls == ["shutdown", 130]


def test_drain_continues_after_processing_error():
    adapter, session = FakeAdapter(error_on=1), FakeSession()
    _drain_observation_queue(
        _queue_with(2), adapter, session, stop_condition=StopCondition(max_iter_num=2)
    )
    assert adapter.count == 2
    assert adapter.closed and session.closed


def test_wait_timeout_is_bounded_by_remaining_time():
    started = time.monotonic() - 9.95
    condition = StopCondition(max_run_time=10)
    assert condition.wait_timeout(started) == pytest.approx(0.05, abs=0.02)
    assert StopCondition().wait_timeout(time.monotonic()) == pytest.approx(1.0)
