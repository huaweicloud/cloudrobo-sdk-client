"""Type-aware action fusion engine for Euler/Quaternion SLERP interpolation.

Extracted from ``SyncRobotClient`` so fusion logic is testable in isolation.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, Optional

from cloudrobo_r2c.common.utils.rotation import (
    euler_to_quat,
    normalize_quat,
    quat_angular_distance,
    quat_to_euler,
    slerp,
)

# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------

_EULER_ORDER_MAP: Dict[str, List[int]] = {
    "rpy": [0, 1, 2],
    "ypr": [2, 0, 1],
    "ryp": [0, 2, 1],
    "pyr": [1, 2, 0],
}

_QUAT_ORDER_MAP: Dict[str, List[int]] = {
    "wxyz": [0, 1, 2, 3],
    "xyzw": [1, 2, 3, 0],
}

_VALID_STRATEGIES = frozenset({"replace", "weighted_average", "nearest_neighbor"})

_DEFAULT_MAX_CATCHUP_RATIO = 0.5
# Below this magnitude a per-dimension lead/step-size is treated as zero.
_LEAD_EPS = 1e-9


# ---------------------------------------------------------------------------
# Domain types
# ---------------------------------------------------------------------------


class StateType(Enum):
    """Physical semantics of each element in ``joint_states.position``.

    Absolute value types (use SLERP for orientations):
        ``joint_angle``  — absolute joint angle (rad)
        ``position_xyz`` — absolute end-effector position (m)
        ``euler``        — absolute end-effector orientation as RPY Euler angles (rad)
        ``quaternion``   — absolute end-effector orientation as quaternion

    Delta value types (use linear interpolation, NO SLERP):
        ``joint_delta``  — per-step joint angle increment (rad/step)
        ``euler_delta``  — per-step end-effector orientation increment as RPY (rad/step)
    """

    JOINT_ANGLE = "joint_angle"
    POSITION_XYZ = "position_xyz"
    EULER = "euler"
    QUATERNION = "quaternion"
    JOINT_DELTA = "joint_delta"
    EULER_DELTA = "euler_delta"


# State types whose reference plan is held (not extrapolated) past the end of
# the residual queue: quaternion components have no per-component increment,
# and deltas already are per-step increments.
_HOLD_TYPES = frozenset({StateType.QUATERNION, StateType.JOINT_DELTA, StateType.EULER_DELTA})


@dataclass
class _TypeGroup:
    """Contiguous run of position elements sharing the same ``StateType``."""

    start_index: int
    end_index: int  # exclusive
    state_type: StateType

    @property
    def size(self) -> int:
        return self.end_index - self.start_index


@dataclass
class ScheduledActionStep:
    """A single action step with a timestep and payload."""

    timestep: int
    payload: Dict[str, Any]
    #: Chunk id this step came from.  ``-1`` marks a standalone (preemptive)
    #: action that is not tied to the observation/action control flow, so it
    #: survives the queue cleanup when the cloud stops publishing actions.
    action_id: int = 0


@dataclass
class _QueueJointSnapshot:
    """Snapshot of unconsumed action steps exported from the action queue."""

    positions: List[List[float]]
    steps: List[ScheduledActionStep]


# ---------------------------------------------------------------------------
# FusionEngine
# ---------------------------------------------------------------------------


class FusionEngine:
    """Blend consecutive action chunks with type-aware interpolation.

    Supports three strategies:

    - ``"replace"`` — new chunk replaces the old queue entirely (no-op).
    - ``"weighted_average"`` — cross-fade between the old plan and the
      new chunk.  The fade length is at least ``window_size`` steps and
      grows with the lead of the old plan over the new chunk so late
      chunks never blend into backwards-moving commands.
    - ``"nearest_neighbor"`` — find the best-matching step in the new chunk.

    When *state_types* is configured, each contiguous group of elements
    is interpolated according to its physical semantics: linear for
    joint angles / positions / delta values, Euler-angle SLERP, and
    Quaternion SLERP.

    Usage::

        # Absolute joint + pose
        engine = FusionEngine(
            state_types=["joint_angle"] * 6 + ["euler"] * 3,
            state_type_order={"euler": "rpy"},
            strategy="weighted_average",
            window_size=10,
        )
        fused = engine.apply(old_snapshot, new_steps)

        # Delta joint + delta pose (linear interpolation, no SLERP)
        engine = FusionEngine(
            state_types=["joint_delta"] * 6 + ["euler_delta"] * 3,
            strategy="weighted_average",
            window_size=10,
        )
        fused = engine.apply(old_snapshot, new_steps)
    """

    def __init__(
        self,
        *,
        state_types: Optional[List[str]] = None,
        state_type_order: Optional[Dict[str, str]] = None,
        strategy: str = "replace",
        window_size: int = 10,
        max_catchup_ratio: float = _DEFAULT_MAX_CATCHUP_RATIO,
    ) -> None:
        _validate_fusion_config(
            state_types, state_type_order, strategy, window_size, max_catchup_ratio
        )

        self.strategy = strategy
        self.window_size = window_size
        self.max_catchup_ratio = float(max_catchup_ratio)
        self.state_types: Optional[List[str]] = (
            list(state_types) if state_types is not None else None
        )
        self.state_type_order: Dict[str, str] = (
            dict(state_type_order) if state_type_order is not None else {}
        )
        self._type_groups: Optional[List[_TypeGroup]] = (
            self._build_type_groups(self.state_types) if self.state_types else None
        )

    @property
    def is_active(self) -> bool:
        """True when type-aware fusion is fully configured and enabled."""
        return bool(self.state_types) and self.strategy != "replace"

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def apply(
        self,
        old: _QueueJointSnapshot,
        new_steps: List[ScheduledActionStep],
        *,
        current_position: Optional[List[float]] = None,
        anchor_position: Optional[List[float]] = None,
    ) -> List[ScheduledActionStep]:
        """Fuse *old* queue snapshot with incoming *new_steps*.

        Args:
            old: Snapshot of the current (old) action queue.
            new_steps: Incoming action steps to fuse.  When empty, the old
                queue is returned untouched (an empty chunk never discards
                steps that are still pending).
            current_position: Last published observation position, used as
                the reference anchor by ``nearest_neighbor`` strategy.  When
                ``None``, falls back to ``old.positions[0]``.
            anchor_position: Last executed command position.  Used by
                ``weighted_average`` as the starting point of the old
                trajectory when the old queue is empty, so a late chunk is
                still blended from where the robot actually is instead of
                being appended raw.
        """
        if not new_steps:
            return list(old.steps)

        if self.strategy == "replace":
            return list(new_steps)
        elif self.strategy == "weighted_average":
            if not old.steps and anchor_position is None:
                return list(new_steps)
            return self._fusion_weighted_average(old, new_steps, anchor_position=anchor_position)
        elif self.strategy == "nearest_neighbor":
            return self._fusion_nearest_neighbor(
                old, new_steps, current_position=current_position
            )
        else:
            return list(new_steps)

    # ------------------------------------------------------------------
    # Type group construction
    # ------------------------------------------------------------------

    @staticmethod
    def _build_type_groups(state_types: List[str]) -> List[_TypeGroup]:
        """Scan ``state_types`` and merge consecutive same-type elements."""
        if not state_types:
            raise ValueError("state_types must be non-empty when provided")

        groups: List[_TypeGroup] = []
        current_type = StateType(state_types[0])
        start = 0

        for i in range(1, len(state_types)):
            t = StateType(state_types[i])
            if t != current_type:
                groups.append(
                    _TypeGroup(start_index=start, end_index=i, state_type=current_type)
                )
                current_type = t
                start = i

        groups.append(
            _TypeGroup(
                start_index=start,
                end_index=len(state_types),
                state_type=current_type,
            )
        )
        return groups

    # ------------------------------------------------------------------
    # Order resolution
    # ------------------------------------------------------------------

    def _get_order(self, kind: str, default: str) -> List[int]:
        raw = self.state_type_order.get(kind, default)
        if kind == "euler":
            return _EULER_ORDER_MAP[raw]
        elif kind == "quaternion":
            return _QUAT_ORDER_MAP[raw]
        return list(range(3 if kind == "euler" else 4))

    # ------------------------------------------------------------------
    # Interpolation
    # ------------------------------------------------------------------

    def _interpolate_group(
        self,
        group: _TypeGroup,
        old_positions: List[float],
        new_positions: List[float],
        alpha: float,
        beta: float,
    ) -> List[float]:
        """Blend one ``_TypeGroup`` span with awareness of its physical semantics."""
        dims = min(len(old_positions), len(new_positions))
        end = min(group.end_index, dims)
        start = min(group.start_index, end)

        if start >= end:
            return []

        if group.state_type == StateType.EULER:
            if end - start < 3:
                return [
                    alpha * old_positions[start + k] + beta * new_positions[start + k]
                    for k in range(end - start)
                ]
            order = self._get_order("euler", "rpy")
            old_vals = [old_positions[start + order[k]] for k in range(3)]
            new_vals = [new_positions[start + order[k]] for k in range(3)]
            q1 = list(euler_to_quat(old_vals[0], old_vals[1], old_vals[2]))
            q2 = list(euler_to_quat(new_vals[0], new_vals[1], new_vals[2]))
            q_blended = slerp(q1, q2, beta)
            r, p, y = quat_to_euler(
                q_blended[0], q_blended[1], q_blended[2], q_blended[3]
            )
            result = [0.0, 0.0, 0.0]
            result[order[0]] = r
            result[order[1]] = p
            result[order[2]] = y
            return result

        elif group.state_type == StateType.QUATERNION:
            if end - start < 4:
                return [
                    alpha * old_positions[start + k] + beta * new_positions[start + k]
                    for k in range(end - start)
                ]
            order = self._get_order("quaternion", "wxyz")
            old_q = [old_positions[start + order[k]] for k in range(4)]
            new_q = [new_positions[start + order[k]] for k in range(4)]
            q1 = normalize_quat(old_q)
            q2 = normalize_quat(new_q)
            q_blended = slerp(q1, q2, beta)
            result = [0.0, 0.0, 0.0, 0.0]
            for k in range(4):
                result[order[k]] = q_blended[k]
            return result

        else:
            return [
                alpha * old_positions[start + k] + beta * new_positions[start + k]
                for k in range(end - start)
            ]

    # ------------------------------------------------------------------
    # Distance
    # ------------------------------------------------------------------

    def _group_distance(
        self,
        group: _TypeGroup,
        a: List[float],
        b: List[float],
    ) -> float:
        """Compute squared distance for one ``_TypeGroup`` span."""
        dims = min(len(a), len(b))
        end = min(group.end_index, dims)
        start = min(group.start_index, end)

        if start >= end:
            return 0.0

        if group.state_type == StateType.EULER:
            if end - start < 3:
                return sum(
                    (a[start + k] - b[start + k]) ** 2 for k in range(end - start)
                )
            order = self._get_order("euler", "rpy")
            old_vals = [a[start + order[k]] for k in range(3)]
            new_vals = [b[start + order[k]] for k in range(3)]
            q1 = list(euler_to_quat(old_vals[0], old_vals[1], old_vals[2]))
            q2 = list(euler_to_quat(new_vals[0], new_vals[1], new_vals[2]))
            d = quat_angular_distance(q1, q2)
            return d * d

        elif group.state_type == StateType.QUATERNION:
            if end - start < 4:
                return sum(
                    (a[start + k] - b[start + k]) ** 2 for k in range(end - start)
                )
            order = self._get_order("quaternion", "wxyz")
            old_q = [a[start + order[k]] for k in range(4)]
            new_q = [b[start + order[k]] for k in range(4)]
            q1 = normalize_quat(old_q)
            q2 = normalize_quat(new_q)
            d = quat_angular_distance(q1, q2)
            return d * d

        else:
            return sum(
                (a[start + k] - b[start + k]) ** 2 for k in range(end - start)
            )

    # ------------------------------------------------------------------
    # Fusion strategies
    # ------------------------------------------------------------------

    @staticmethod
    def _build_fused_step(
        old_step: ScheduledActionStep,
        blended_position: List[float],
        action_id: int = 0,
    ) -> ScheduledActionStep:
        payload = dict(old_step.payload)
        joint_states = dict(payload.get("joint_states", {}))
        joint_states["position"] = list(blended_position)
        payload["joint_states"] = joint_states
        return ScheduledActionStep(
            timestep=old_step.timestep, payload=payload, action_id=action_id
        )

    def _fusion_weighted_average(
        self,
        old: _QueueJointSnapshot,
        new_steps: List[ScheduledActionStep],
        *,
        anchor_position: Optional[List[float]] = None,
    ) -> List[ScheduledActionStep]:
        """Cross-fade from the old plan to the new chunk without pulling back.

        The old plan is what the robot was about to execute: the residual
        queue steps, extrapolated beyond them when the queue is shorter
        than the fade, or the last executed command when the queue is
        empty.  The new chunk starts from where the robot was when the
        observation was taken, so the old plan leads it by ``lead`` (the
        distance the robot covered during inference + observation latency).

        A fixed-length fade has to absorb ``lead`` in ``window_size``
        steps; once ``lead`` exceeds what one step of travel can give up
        (``lead > window * step``) the blended commands move backwards.
        Here the fade length grows with the lead so that no more than
        ``max_catchup_ratio`` of the new plan's per-step travel is spent
        on catching up, and never shrinks below ``window_size``::

            fade_steps = max(window_size, ceil(1.5 * lead / (ratio * step)))

        The old weight follows a smoothstep from 1 (first fused step is
        exactly the old plan, so it joins the last executed command) to 0
        with zero slope at both ends, which removes the hard switch at the
        end of the window.  The smoothstep descends by at most ``1.5 /
        fade_steps`` per step, hence the factor 1.5 above: the catch-up
        correction then never exceeds ``ratio * step`` per step and the
        command speed stays within ``[1 - ratio, 1 + ratio]`` of the new
        plan's speed, so it never reverses.  Orientation groups measure
        lead and step as angular distances and still blend through SLERP.
        """
        W = self.window_size
        M = len(old.steps)
        N = len(new_steps)
        if W <= 0 or N == 0:
            return list(new_steps)

        new_positions = [self._step_position(step) for step in new_steps]
        dims = min(len(p) for p in new_positions)
        if M:
            dims = min(dims, min(len(p) for p in old.positions))
        if dims <= 0:
            return list(new_steps)

        groups = self._type_groups or [
            _TypeGroup(start_index=0, end_index=dims, state_type=StateType.JOINT_ANGLE)
        ]
        refs = self._old_reference_positions(
            groups, old, new_positions, anchor_position=anchor_position
        )

        # Per-group fade length: at least window_size steps, long enough
        # that catching up the lead never costs more than ratio * step of
        # forward travel per step (the smoothstep descends at most 1.5 /
        # fade per step).  A stationary new plan cannot be caught up by
        # travelling, so spread the correction over the whole chunk.
        fades: List[int] = []
        for group in groups:
            lead = math.sqrt(self._group_distance(group, refs[0], new_positions[0]))
            if lead < _LEAD_EPS:
                fades.append(W)
                continue
            step = self._group_step_size(group, new_positions)
            if step < _LEAD_EPS:
                fades.append(max(W, N))
                continue
            fades.append(max(W, math.ceil(1.5 * lead / (self.max_catchup_ratio * step))))

        # A fused plan belongs to the incoming chunk: even steps kept from
        # the old queue are no longer standalone actions, so they inherit the
        # chunk's action id for the subscriber-gone cleanup.
        fused_action_id = new_steps[0].action_id
        result: List[ScheduledActionStep] = []
        for i in range(N):
            alphas = [self._fade_weight(i, fade) for fade in fades]
            if max(alphas, default=0.0) <= 0.0:
                result.append(new_steps[i])
                continue

            blended = list(new_positions[i])
            for group, alpha in zip(groups, alphas):
                if alpha <= 0.0:
                    continue
                segment = self._interpolate_group(
                    group, refs[i], new_positions[i], alpha, 1.0 - alpha
                )
                if segment:
                    blended[group.start_index : group.start_index + len(segment)] = segment

            # Inside the residual queue keep the old step's payload and
            # timestep (only the position is blended), as before.
            base = old.steps[i] if i < M else new_steps[i]
            result.append(
                self._build_fused_step(base, blended, action_id=fused_action_id)
            )
        return result
    @staticmethod
    def _step_position(step: ScheduledActionStep) -> List[float]:
        position = step.payload.get("joint_states", {}).get("position", [])
        return position if isinstance(position, list) else []
    @staticmethod
    def _fade_weight(index: int, fade_steps: int) -> float:
        """Old-plan weight for step *index* of a *fade_steps*-long fade.

        Smoothstep from 1 at the first step to 0 at ``fade_steps`` with
        zero slope at both ends.  Its steepest descent is ``1.5 /
        fade_steps`` per step, which bounds the catch-up speed.
        """
        if fade_steps <= 0:
            return 0.0
        u = 1.0 - index / fade_steps
        if u <= 0.0:
            return 0.0
        if u >= 1.0:
            return 1.0
        return u * u * (3.0 - 2.0 * u)
    def _group_step_size(self, group: _TypeGroup, positions: List[List[float]]) -> float:
        """Median per-step travel of *positions* within *group*."""
        sizes = []
        for a, b in zip(positions, positions[1:]):
            sizes.append(math.sqrt(max(self._group_distance(group, a, b), 0.0)))
        return float(statistics.median(sizes)) if sizes else 0.0

    def _old_reference_positions(
        self,
        groups: List[_TypeGroup],
        old: _QueueJointSnapshot,
        new_positions: List[List[float]],
        *,
        anchor_position: Optional[List[float]],
    ) -> List[List[float]]:
        """Old-plan position for every index of the new chunk.

        Residual queue steps are used as they are.  Beyond the queue the
        plan is extrapolated: scalar groups (angles, positions, Euler
        angles) continue with their last per-step increment (or the new
        plan's increment when the queue is too short to estimate one),
        while quaternion and delta groups hold their last value.  With an
        empty queue the plan starts at *anchor_position* (the last executed
        command) and follows the new plan's increment.  Dimensions the plan
        cannot cover take the new value, i.e. a zero lead.
        """
        M = len(old.steps)
        N = len(new_positions)
        dims = min(len(p) for p in new_positions)
        anchor = list(anchor_position) if anchor_position is not None else None
        euler_dims = self._typed_dims(groups, dims, (StateType.EULER,))

        if M == 0:
            if anchor is None:
                # apply() only calls with an anchor for an empty queue; without
                # one there is no old plan to fade from, so start from the new one.
                anchor = list(new_positions[0])
            increment = self._wrap_dims(
                self._median_signed_step(new_positions, dims), euler_dims
            )
            refs: List[List[float]] = []
            for i in range(N):
                ref = [
                    anchor[j] + (i + 1) * increment[j] if j < len(anchor) else new_positions[i][j]
                    for j in range(dims)
                ]
                self._hold_orientation(groups, ref, anchor)
                refs.append(ref)
            return refs

        last = old.positions[M - 1]
        if M >= 2:
            prev = old.positions[M - 2]
            increment = [last[j] - prev[j] if j < len(prev) else 0.0 for j in range(dims)]
        else:
            increment = self._median_signed_step(new_positions, dims)
        increment = self._wrap_dims(increment, euler_dims)

        refs = []
        for i in range(N):
            if i < M:
                refs.append(old.positions[i])
                continue
            ref = [last[j] if j < len(last) else new_positions[i][j] for j in range(dims)]
            k = i - M + 1
            for group in groups:
                if group.state_type in _HOLD_TYPES:
                    continue
                for j in range(group.start_index, min(group.end_index, dims)):
                    ref[j] = last[j] + k * increment[j]
            refs.append(ref)
        return refs

    @staticmethod
    def _typed_dims(groups: List[_TypeGroup], dims: int, types) -> List[bool]:
        """Mask of dimensions belonging to a group whose type is in *types*."""
        mask = [False] * dims
        for group in groups:
            if group.state_type in types:
                for j in range(group.start_index, min(group.end_index, dims)):
                    mask[j] = True
        return mask

    @staticmethod
    def _wrap_dims(increment: List[float], mask: List[bool]) -> List[float]:
        """Wrap selected angle increments into (-pi, pi] (Euler wrap-around)."""
        two_pi = 2.0 * math.pi
        return [
            ((value + math.pi) % two_pi) - math.pi if j < len(mask) and mask[j] else value
            for j, value in enumerate(increment)
        ]

    @staticmethod
    def _hold_orientation(groups: List[_TypeGroup], ref: List[float], source: List[float]) -> None:
        """Copy quaternion and delta groups from *source* into *ref* in place."""
        for group in groups:
            if group.state_type not in _HOLD_TYPES:
                continue
            for j in range(group.start_index, min(group.end_index, len(ref), len(source))):
                ref[j] = source[j]

    @staticmethod
    def _median_signed_step(positions: List[List[float]], dims: int) -> List[float]:
        """Per-dimension median signed increment between consecutive steps."""
        increments: List[float] = []
        for j in range(dims):
            diffs = [
                float(b[j]) - float(a[j])
                for a, b in zip(positions, positions[1:])
                if len(a) > j and len(b) > j
            ]
            increments.append(float(statistics.median(diffs)) if diffs else 0.0)
        return increments

    def _fusion_nearest_neighbor(
        self,
        old: _QueueJointSnapshot,
        new_steps: List[ScheduledActionStep],
        *,
        current_position: Optional[List[float]] = None,
    ) -> List[ScheduledActionStep]:
        """Find the step in *new_steps* closest to the reference anchor.

        Uses *current_position* (the robot's actual joint state) as the
        reference anchor when available.  Falls back to
        ``old.positions[0]`` when *current_position* is ``None``.  If
        neither is available the full *new_steps* chunk is returned
        unchanged.
        """
        # ── resolve reference anchor ─────────────────────────────────
        reference: Optional[List[float]] = None
        if current_position is not None:
            reference = current_position
        elif old.positions:
            reference = old.positions[0]

        if reference is None:
            return list(new_steps)

        new_positions = [
            step.payload.get("joint_states", {}).get("position", [])
            for step in new_steps
        ]

        best_index = 0
        best_distance = float("inf")
        for idx, pos in enumerate(new_positions):
            if not isinstance(pos, list):
                continue
            if not pos:
                continue

            if self._type_groups:
                dist_sq = 0.0
                for group in self._type_groups:
                    dist_sq += self._group_distance(group, reference, pos)
                dist = math.sqrt(dist_sq)
            else:
                dims = min(len(reference), len(pos))
                dist = math.sqrt(
                    sum((reference[d] - float(pos[d])) ** 2 for d in range(dims))
                )

            if dist < best_distance:
                best_distance = dist
                best_index = idx

        if best_distance == float("inf"):
            return list(new_steps)

        return list(new_steps[best_index:])


# ---------------------------------------------------------------------------
# Config validation (extracted from SyncRobotClient.__init__)
# ---------------------------------------------------------------------------


def _validate_fusion_config(
    state_types: Optional[List[str]],
    state_type_order: Optional[Dict[str, str]],
    strategy: str,
    window_size: int,
    max_catchup_ratio: float = _DEFAULT_MAX_CATCHUP_RATIO,
) -> None:
    if strategy not in _VALID_STRATEGIES:
        raise ValueError(
            f"fusion_strategy must be one of {_VALID_STRATEGIES}, "
            f"got '{strategy}'"
        )
    if window_size < 0:
        raise ValueError("fusion_window_size must be >= 0")
    if not 0.0 < max_catchup_ratio < 1.0:
        raise ValueError(
            f"fusion max_catchup_ratio must be within (0, 1), got {max_catchup_ratio!r}"
        )

    _VALID_STATE_TYPES = {e.value for e in StateType}
    if state_types is not None:
        for i, st in enumerate(state_types):
            if st not in _VALID_STATE_TYPES:
                raise ValueError(
                    f"state_types[{i}] must be one of {_VALID_STATE_TYPES}, got {st!r}"
                )

    _VALID_EULER_ORDERS = {"rpy", "ypr", "ryp", "pyr"}
    _VALID_QUAT_ORDERS = {"wxyz", "xyzw"}
    if state_type_order is not None:
        euler_order = state_type_order.get("euler", "rpy")
        quat_order = state_type_order.get("quaternion", "wxyz")
        if euler_order not in _VALID_EULER_ORDERS:
            raise ValueError(
                f"state_type_order['euler'] must be one of {_VALID_EULER_ORDERS}, "
                f"got {euler_order!r}"
            )
        if quat_order not in _VALID_QUAT_ORDERS:
            raise ValueError(
                f"state_type_order['quaternion'] must be one of {_VALID_QUAT_ORDERS}, "
                f"got {quat_order!r}"
            )
