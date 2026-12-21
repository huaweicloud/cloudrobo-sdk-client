"""Async fusion integration tests for ``SyncRobotClient``.

覆盖 action 晚到（队列并列步数少于融合窗口、甚至队列为空）时的入队路径：

- 队列已空时仍以最后执行的命令为锚点做过渡，而不是原样追加新 chunk；
- 入队异常后 ``_fusion_in_progress`` 门控一定被清除（控制循环不会卡死）；
- 空 chunk（被 n-skip 全部切掉）不再清空未执行步；
- ``fusion.max_catchup_ratio`` 配置透传；
- 按 tick 驱动的端到端仿真：延迟超过阈值时命令序列单调、无跳变。

不启动控制线程，直接调用私有方法；机器人跟踪、观测与云端策略在测试内建模。
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from cloudrobo_r2c.common.models import Actions
from cloudrobo_r2c.core.fusion import ScheduledActionStep
from cloudrobo_r2c.sync_client import _parse_async_request_options

V = 0.01  # 云端策略每步前进量（单关节）
RATIO = 0.5


class _FakeTransport:
    def __init__(self) -> None:
        self.published: List[tuple] = []
        self.subscriptions: List[tuple] = []

    def publish(self, topic: str, payload: bytes) -> None:
        self.published.append((topic, payload))

    def subscribe(self, topic: str, handler: Any) -> None:
        self.subscriptions.append((topic, handler))


class _FakeAdapter:
    """记录下发的设备命令；不模拟跟踪（由测试自己建模）。"""

    def __init__(self) -> None:
        self.sent: List[List[float]] = []

    def connect(self) -> None:
        pass

    def disconnect(self) -> None:
        pass

    def send_action(self, command: Any) -> None:
        self.sent.append([float(v) for v in command["joint_positions"]])


class _PassThroughTranslator:
    def r2c_to_device(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return {"joint_positions": list(payload["joint_states"]["position"])}


def _chunk(start: float, count: int, action_id: int, timestep: int = 0) -> Actions:
    """云端从观测位置外推的匀速 chunk：第 i 步 = start + i * V。"""
    return Actions.from_dict(
        {
            "timestamp": timestep,
            "id": action_id,
            "chunk_size": count,
            "joint_states": {
                "names": ["j1"],
                "position": [[start + i * V] for i in range(count)],
                "velocity": [],
                "torque": [],
            },
            "end_effector_states": {"names": [], "position": [], "velocity": [], "torque": []},
            "end_effector_poses": {},
            "localization": {"odom_pose": [], "map_pose": []},
            "extensions": {},
        }
    )


def _client_with_ratio(ratio: float, strategy: str = "weighted_average", threshold: int = 24):
    from cloudrobo_r2c.client.session import R2CSession
    from cloudrobo_r2c.sync_client import SyncRobotClient

    adapter = _FakeAdapter()
    adapter.connect()
    session = R2CSession(
        transport=_FakeTransport(), client_id="test", project_id="p", device_id="d"
    )
    client = SyncRobotClient(
        session=session,
        hardware_adapter=adapter,
        translator=_PassThroughTranslator(),
        target_fps=16,
        publish_trigger_threshold=threshold,
        fusion_strategy=strategy,
        fusion_window_size=8,
        fusion_max_catchup_ratio=ratio,
        state_types=["joint_angle"],
    )
    client._latest_observation_id = 1
    return client, adapter


def _client(strategy: str = "weighted_average", threshold: int = 24):
    return _client_with_ratio(RATIO, strategy=strategy, threshold=threshold)


def _queued_positions(client) -> List[float]:
    return [
        step.payload["joint_states"]["position"][0] for step in list(client._action_queue.queue)
    ]


def _assert_bounded(commands: List[float]) -> None:
    lo, hi = (1.0 - RATIO) * V - 1e-6, (1.0 + RATIO) * V + 1e-6
    deltas = [b - a for a, b in zip(commands, commands[1:])]
    outside = [d for d in deltas if not lo <= d <= hi]
    message = (
        f"command steps outside [{lo:.4f}, {hi:.4f}]: "
        f"min={min(deltas):.4f} max={max(deltas):.4f}"
    )
    assert not outside, message


# ---------------------------------------------------------------------------
# Enqueue path
# ---------------------------------------------------------------------------


def test_late_chunk_is_blended_from_last_executed_command_when_queue_empty():
    client, _ = _client()
    client._last_executed_chunk_action = [1.00]

    client._enqueue_action_chunk(_chunk(0.80, 32, action_id=1))

    queued = _queued_positions(client)
    assert len(queued) == 32
    assert queued[0] == pytest.approx(1.00 + V)
    _assert_bounded(queued)
    assert not client._fusion_in_progress.is_set()


def test_queue_without_executed_command_still_appends_raw_chunk():
    client, _ = _client()
    assert client._last_executed_chunk_action is None

    client._enqueue_action_chunk(_chunk(0.80, 4, action_id=1))

    assert _queued_positions(client) == pytest.approx([0.80 + i * V for i in range(4)])


def test_short_residual_queue_is_blended_without_backward_step():
    client, _ = _client()
    for value in (1.00, 1.01):  # old plan leads the late chunk by 20 steps
        client._push_action_step(
            ScheduledActionStep(timestep=0, payload={"joint_states": {"position": [value]}})
        )

    client._enqueue_action_chunk(_chunk(0.80, 32, action_id=1))

    queued = _queued_positions(client)
    assert len(queued) == 32  # one fused plan, not the old remainder plus the chunk
    assert queued[0] == pytest.approx(1.00)
    _assert_bounded(queued)


def test_fusion_gate_is_cleared_when_enqueue_raises():
    client, _ = _client()
    client._last_executed_chunk_action = [1.00]

    def _boom(*_args, **_kwargs):
        raise RuntimeError("fusion exploded")

    client._apply_n_skip = _boom  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="fusion exploded"):
        client._enqueue_action_chunk(_chunk(0.80, 4, action_id=1))

    assert not client._fusion_in_progress.is_set()


def test_chunk_fully_skipped_by_n_skip_keeps_pending_steps():
    client, _ = _client()
    for value in (1.00, 1.01, 1.02):
        client._push_action_step(
            ScheduledActionStep(timestep=0, payload={"joint_states": {"position": [value]}})
        )
    client._actions_consumed_since_publish = 8  # >= chunk_size

    client._enqueue_action_chunk(_chunk(0.80, 8, action_id=1))

    assert _queued_positions(client) == pytest.approx([1.00, 1.01, 1.02])


def test_max_catchup_ratio_is_parsed_from_config():
    runtime = {
        "async_request": {
            "enabled": True,
            "publish_trigger_threshold": 24,
            "fusion": {
                "strategy": "weighted_average",
                "window_size": 8,
                "max_catchup_ratio": 0.3,
                "state_types": ["joint_angle"],
            },
        }
    }

    options = _parse_async_request_options(runtime)

    assert options["fusion_max_catchup_ratio"] == pytest.approx(0.3)
    assert _parse_async_request_options({})["fusion_max_catchup_ratio"] == pytest.approx(0.5)


def test_invalid_max_catchup_ratio_is_rejected_at_construction():
    with pytest.raises(ValueError, match="max_catchup_ratio"):
        _client_with_ratio(1.0)
    with pytest.raises(ValueError, match="max_catchup_ratio"):
        _client_with_ratio(0.0)


# ---------------------------------------------------------------------------
# Tick-level simulation: late chunks, no residual overlap
# ---------------------------------------------------------------------------


def _simulate(client, adapter, latency_ticks: int, ticks: int = 400) -> List[float]:
    """Drive the real enqueue/execute path with a fixed action latency.

    Model: the robot tracks commands with a one-pole filter, observations
    are one tick old, the policy extrapolates ``V`` per step from the
    observed position, and its answer arrives ``latency_ticks`` later.
    Publishing is modelled by its side effects only (new observation id,
    awaiting flag, consumed counter reset).
    """
    gain = 0.6
    x = 0.0
    history: List[float] = [0.0]
    pending: List[tuple] = []  # (delivery_tick, observation position, action id)
    obs_id = 1
    for tick in range(ticks):
        if client._apply_one_action_step():
            cmd = adapter.sent[-1][0]
            x += gain * (cmd - x)
        history.append(x)

        depth = client._action_queue.qsize()
        awaiting = client._awaiting_action.is_set()
        if depth <= client.publish_trigger_threshold and not awaiting:
            obs_id += 1
            obs_pos = history[-2]
            client._latest_observation_id = obs_id
            client._awaiting_action.set()
            client._actions_consumed_since_publish = 0
            pending.append((tick + latency_ticks, obs_pos, obs_id))

        while pending and pending[0][0] <= tick:
            _, obs_pos, action_id = pending.pop(0)
            client._enqueue_action_chunk(_chunk(obs_pos + V, 32, action_id, timestep=tick))
    return [cmd[0] for cmd in adapter.sent]


def test_late_chunks_produce_monotonic_commands_without_jumps():
    client, adapter = _client()
    assert client._fusion_engine.is_active

    commands = _simulate(client, adapter, latency_ticks=16)

    assert len(commands) > 200
    _assert_bounded(commands[100:])


def test_very_late_chunks_produce_monotonic_commands_without_jumps():
    client, adapter = _client()

    commands = _simulate(client, adapter, latency_ticks=24)

    assert len(commands) > 100
    _assert_bounded(commands[100:])


def test_replace_strategy_shows_the_jump_the_fusion_removes():
    """Same scenario without fusion: the raw chunk starts several steps away."""
    client, adapter = _client(strategy="replace")
    assert not client._fusion_engine.is_active

    commands = _simulate(client, adapter, latency_ticks=16)

    jumps = [abs(b - a) for a, b in zip(commands[100:], commands[101:])]
    assert max(jumps) > 3 * V
