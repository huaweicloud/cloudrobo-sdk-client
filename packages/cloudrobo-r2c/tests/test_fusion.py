"""Unit tests for ``cloudrobo_r2c.core.fusion.FusionEngine``.

聚焦 ``weighted_average`` 在"action 晚到、队列并列步数少于融合窗口"时的
行为：

- 过渡长度不随并列步数压缩，且按新旧计划之间的超前量（lead）自动加长；
- 过渡期内每步命令的前进量始终在新计划步长的 ``[1 - ratio, 1 + ratio]``
  内，不会倒退，也不会在窗口末尾硬切；
- 队列为空时以最后执行的命令为锚点继续过渡（而不是原样追加）；
- 空的新 chunk 不再清空未执行步。

所有测试用单关节（或显式 ``state_types``）的线性轨迹，解析可算。
"""

from __future__ import annotations

import math
from typing import List

import pytest
from cloudrobo_r2c.core.fusion import (
    FusionEngine,
    ScheduledActionStep,
    _QueueJointSnapshot,
)

V = 0.01  # new plan travel per step
RATIO = 0.5


def _step(position: List[float], timestep: int = 0) -> ScheduledActionStep:
    return ScheduledActionStep(
        timestep=timestep, payload={"joint_states": {"position": list(position)}}
    )


def _ramp(start: float, count: int, step: float = V, t0: int = 0) -> List[ScheduledActionStep]:
    return [_step([start + i * step], timestep=t0 + i) for i in range(count)]


def _snapshot(steps: List[ScheduledActionStep]) -> _QueueJointSnapshot:
    return _QueueJointSnapshot(
        positions=[list(s.payload["joint_states"]["position"]) for s in steps], steps=steps
    )


def _positions(steps: List[ScheduledActionStep]) -> List[List[float]]:
    return [list(s.payload["joint_states"]["position"]) for s in steps]


def _engine(window: int = 8, ratio: float = RATIO, state_types=None) -> FusionEngine:
    return FusionEngine(
        state_types=state_types if state_types is not None else ["joint_angle"],
        strategy="weighted_average",
        window_size=window,
        max_catchup_ratio=ratio,
    )


def _assert_bounded_increments(positions: List[List[float]], ratio: float = RATIO) -> None:
    """Every step advances by [1 - ratio, 1 + ratio] * V along the first dim."""
    lo, hi = (1.0 - ratio) * V - 1e-9, (1.0 + ratio) * V + 1e-9
    for prev, cur in zip(positions, positions[1:]):
        delta = cur[0] - prev[0]
        assert lo <= delta <= hi, f"step delta {delta:.5f} outside [{lo:.5f}, {hi:.5f}]"


# ---------------------------------------------------------------------------
# Fade length adapts to the lead instead of compressing with the overlap
# ---------------------------------------------------------------------------


def test_short_overlap_with_large_lead_never_pulls_back():
    """2 residual steps, old plan 20 steps ahead: fixed 8-step window reversed."""
    engine = _engine(window=8)
    old = _snapshot(_ramp(1.00, 2))  # leads the new plan by 0.20 = 20 steps
    new = _ramp(0.80, 32)

    fused = engine.apply(old, new)

    assert len(fused) == 32
    out = _positions(fused)
    # Joins the old plan exactly where it was (first fused step = old step 0).
    assert out[0][0] == pytest.approx(1.00)
    assert fused[0].timestep == old.steps[0].timestep
    _assert_bounded_increments(out)
    # Lead is too large to absorb in one chunk: the tail still trails the new
    # plan slightly, and the next chunk continues the fade.
    assert out[-1][0] > 0.80 + 31 * V
    assert out[-1][0] < 1.00 + 33 * V


def test_single_residual_step_with_large_lead_never_pulls_back():
    engine = _engine(window=8)
    old = _snapshot(_ramp(1.00, 1))  # 10 steps ahead of new[0] = 0.90
    new = _ramp(0.90, 32)

    out = _positions(engine.apply(old, new))

    assert out[0][0] == pytest.approx(1.00)
    _assert_bounded_increments(out)


def test_fade_never_reverses_for_any_catchup_ratio_below_one():
    lead = 0.20
    for ratio in (0.1, 0.5, 0.9, 0.99):
        engine = _engine(window=8, ratio=ratio)
        out = _positions(engine.apply(_snapshot(_ramp(0.80 + lead, 2)), _ramp(0.80, 32)))
        _assert_bounded_increments(out, ratio)


def test_small_lead_uses_configured_window_then_hands_over():
    engine = _engine(window=8)
    old = _snapshot(_ramp(1.00, 3))  # leads by 0.02, fade stays at window=8
    new = _ramp(0.98, 32, t0=100)

    fused = engine.apply(old, new)
    out = _positions(fused)

    assert len(fused) == 32
    for i in range(8):
        u = 1.0 - i / 8
        expected_alpha = u * u * (3.0 - 2.0 * u)
        assert out[i][0] == pytest.approx(0.98 + i * V + expected_alpha * 0.02)
    # Beyond the window the new steps are handed over untouched.
    for i in range(8, 32):
        assert fused[i] is new[i]


def test_old_payload_kept_inside_residual_queue_only():
    engine = _engine(window=8)
    old = _snapshot(_ramp(1.00, 3, t0=50))
    new = _ramp(0.98, 32, t0=100)

    fused = engine.apply(old, new)

    assert [s.timestep for s in fused[:3]] == [50, 51, 52]
    assert [s.timestep for s in fused[3:]] == list(range(103, 132))


def test_fused_steps_belong_to_the_incoming_chunk():
    """Standalone (id=-1) steps absorbed by fusion are no longer standalone."""
    engine = _engine(window=8)
    old_steps = _ramp(1.00, 3, t0=50)
    for step in old_steps:
        step.action_id = -1
    new = _ramp(0.98, 32, t0=100)
    for step in new:
        step.action_id = 7

    fused = engine.apply(_snapshot(old_steps), new)

    assert [s.action_id for s in fused] == [7] * len(new)


def test_window_size_zero_passes_new_steps_through():
    engine = _engine(window=0)
    old = _snapshot(_ramp(1.00, 2))
    new = _ramp(0.80, 4)

    fused = engine.apply(old, new)

    assert fused == new


# ---------------------------------------------------------------------------
# Zero lead / aligned plans
# ---------------------------------------------------------------------------


def test_aligned_plans_return_new_positions():
    engine = _engine(window=8)
    old = _snapshot(_ramp(1.00, 4))
    new = _ramp(1.00, 16)

    out = _positions(engine.apply(old, new))

    assert [p[0] for p in out] == pytest.approx([p[0] for p in _positions(new)])


# ---------------------------------------------------------------------------
# Empty queue: blend from the last executed command
# ---------------------------------------------------------------------------


def test_empty_queue_blends_from_last_executed_command():
    """Robot (last command 1.00) is 20 steps ahead of a late chunk (0.80)."""
    engine = _engine(window=8)
    new = _ramp(0.80, 32)

    fused = engine.apply(_snapshot([]), new, anchor_position=[1.00])
    out = _positions(fused)

    assert len(fused) == 32
    assert out[0][0] == pytest.approx(1.00 + V)
    _assert_bounded_increments(out)
    assert out[-1][0] > 0.80 + 31 * V


def test_empty_queue_speeds_up_when_robot_trails_the_plan():
    engine = _engine(window=8)
    new = _ramp(0.80, 32)

    out = _positions(engine.apply(_snapshot([]), new, anchor_position=[0.60]))

    assert out[0][0] == pytest.approx(0.60 + V)
    _assert_bounded_increments(out)
    # Catching up is bounded too: never more than (1 + ratio) * V per step.
    assert all(d <= (1.0 + RATIO) * V + 1e-9 for d in (b[0] - a[0] for a, b in zip(out, out[1:])))


def test_empty_queue_without_anchor_returns_new_steps():
    engine = _engine(window=8)
    new = _ramp(0.80, 4)

    assert engine.apply(_snapshot([]), new) == new


def test_stationary_new_plan_spreads_correction_over_whole_chunk():
    engine = _engine(window=8)
    new = _ramp(1.00, 16, step=0.0)

    out = _positions(engine.apply(_snapshot([]), new, anchor_position=[0.80]))

    assert out[0][0] == pytest.approx(0.80)
    assert all(a[0] < b[0] for a, b in zip(out, out[1:]))
    assert out[-1][0] == pytest.approx(1.00 - 0.2 * (1.0 / 16) ** 2 * (3.0 - 2.0 / 16))
    assert out[-1][0] > 0.99


def test_residual_queue_is_extrapolated_beyond_its_length():
    engine = _engine(window=8)
    old = _snapshot(_ramp(1.00, 2))  # lead 0.02 -> fade = window = 8
    new = _ramp(0.98, 12)

    out = _positions(engine.apply(old, new))

    # Old reference keeps climbing at V beyond the residual queue, so the
    # blended path is the same smooth offset curve as inside the queue.
    for i in range(8):
        u = 1.0 - i / 8
        expected_alpha = u * u * (3.0 - 2.0 * u)
        assert out[i][0] == pytest.approx(0.98 + i * V + expected_alpha * 0.02)


# ---------------------------------------------------------------------------
# Empty new chunk keeps pending steps
# ---------------------------------------------------------------------------


def test_empty_new_chunk_keeps_pending_old_steps():
    engine = _engine(window=8)
    old = _snapshot(_ramp(1.00, 3))

    assert engine.apply(old, []) == old.steps


# ---------------------------------------------------------------------------
# Type-aware behaviour
# ---------------------------------------------------------------------------


def test_short_state_types_keep_new_values_on_unlabelled_dims():
    engine = _engine(window=8, state_types=["joint_angle", "joint_angle"])
    old_steps = [_step([1.00 + i * V, 0.5, 0.25, -0.25], timestep=i) for i in range(2)]
    new_steps = [_step([0.80 + i * V, 0.1, 0.3, -0.3], timestep=10 + i) for i in range(16)]

    fused = engine.apply(_snapshot(old_steps), new_steps)
    out = _positions(fused)

    assert all(len(p) == 4 for p in out)  # the fused step keeps the new plan's width
    assert [p[2:] for p in out] == [[0.3, -0.3]] * 16  # unlabelled dims follow the new plan
    assert out[0][:2] == pytest.approx([1.00, 0.5])  # labelled dims join the old plan
    labelled = [p[1] for p in out]
    assert all(0.1 <= value <= 0.5 for value in labelled)
    assert all(b <= a for a, b in zip(labelled, labelled[1:]))  # eases towards 0.1
    _assert_bounded_increments(out)


def test_euler_group_blends_through_slerp():
    engine = _engine(window=8, state_types=["euler", "euler", "euler"])
    old_steps = [_step([0.08 + i * 0.01, 0.0, 0.0], timestep=i) for i in range(4)]
    new_steps = [_step([0.06 + i * 0.01, 0.0, 0.0], timestep=10 + i) for i in range(16)]

    out = _positions(engine.apply(_snapshot(old_steps), new_steps))

    assert out[0] == pytest.approx([0.08, 0.0, 0.0], abs=1e-6)
    rolls = [p[0] for p in out]
    # The old plan is extrapolated past its 4 residual steps (0.08 + i * 0.01);
    # every blend stays between that plan and the new one and never turns back.
    for i in range(8):
        assert 0.06 + i * 0.01 - 1e-9 <= rolls[i]
        assert rolls[i] <= 0.08 + i * 0.01 + 1e-9
    assert all(b >= a for a, b in zip(rolls, rolls[1:]))  # never turns back
    assert rolls[8:] == pytest.approx([0.06 + i * 0.01 for i in range(8, 16)])
    assert all(out[i][1:] == [0.0, 0.0] for i in range(16))


def test_quaternion_group_lead_is_measured_as_angle():
    engine = _engine(window=4, state_types=["quaternion"] * 4)
    # Identity yaw vs 0.4 rad yaw: lead ~0.4 rad, stationary new plan.
    old_steps = [_step([1.0, 0.0, 0.0, 0.0], timestep=i) for i in range(2)]
    half = 0.2
    new_steps = [_step([math.cos(half), 0.0, 0.0, math.sin(half)], timestep=10) for _ in range(12)]

    out = _positions(engine.apply(_snapshot(old_steps), new_steps))

    assert out[0] == pytest.approx([1.0, 0.0, 0.0, 0.0], abs=1e-6)
    # Quaternion components stay normalised throughout the fade.
    for q in out:
        assert sum(c * c for c in q) == pytest.approx(1.0, abs=1e-6)
    assert out[-1] == pytest.approx([math.cos(half), 0.0, 0.0, math.sin(half)], abs=1e-2)


def test_replace_strategy_unchanged():
    engine = FusionEngine(state_types=["joint_angle"], strategy="replace", window_size=8)
    old = _snapshot(_ramp(1.00, 3))
    new = _ramp(0.80, 4)

    assert engine.apply(old, new) == new
    assert engine.apply(old, []) == old.steps


# ---------------------------------------------------------------------------
# Helpers and validation
# ---------------------------------------------------------------------------


def test_fade_weight_smoothstep_endpoints_and_slope():
    w = FusionEngine._fade_weight
    weights = [w(i, 8) for i in range(10)]

    assert weights[0] == 1.0
    assert weights[8] == 0.0 and weights[9] == 0.0
    assert all(a >= b for a, b in zip(weights, weights[1:]))
    assert all(a - b <= 1.5 / 8 + 1e-9 for a, b in zip(weights, weights[1:]))


def test_max_catchup_ratio_validation():
    for bad in (0.0, 1.0, 1.5, -0.1):
        with pytest.raises(ValueError, match="max_catchup_ratio"):
            _engine(ratio=bad)
    assert _engine(ratio=0.05).max_catchup_ratio == 0.05
    assert FusionEngine(strategy="replace").max_catchup_ratio == 0.5
