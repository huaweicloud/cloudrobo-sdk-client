"""chunk 内各序列长度不一致时，不把不同时间步的值拼在一起。"""

import logging

import pytest
from cloudrobo_r2c.common.models import Actions
from cloudrobo_r2c.sync_client import SyncRobotClient


def _actions(chunk_size, position, velocity=(), poses=()):
    return Actions.from_dict(
        {
            "timestamp": 1,
            "id": 1,
            "chunk_size": chunk_size,
            "joint_states": {
                "names": ["j"],
                "position": [[float(i)] for i in position],
                "velocity": [[float(i)] for i in velocity],
                "torque": [],
            },
            "end_effector_poses": {"arm": {"pose": [[float(i)] * 7 for i in poses]}},
        }
    )


@pytest.mark.parametrize(
    "actions, expected",
    [
        (_actions(4, range(4), range(4), range(4)), 4),
        (_actions(4, range(4)), 4),
        (_actions(4, range(4), [9]), 4),  # one velocity shared by the whole chunk
        (_actions(4, [0]), 4),
        (_actions(2, range(4)), 2),
        (_actions(0, range(4)), 1),
    ],
)
def test_consistent_chunks_are_unchanged(actions, expected, caplog):
    with caplog.at_level(logging.WARNING):
        assert SyncRobotClient._usable_chunk_size(actions) == expected
    assert not caplog.records


@pytest.mark.parametrize(
    "actions, expected",
    [
        (_actions(4, range(4), range(2)), 2),
        (_actions(6, range(4)), 4),
        (_actions(4, range(4), poses=range(3)), 3),
    ],
)
def test_inconsistent_chunks_are_truncated_with_warning(actions, expected, caplog):
    with caplog.at_level(logging.WARNING):
        assert SyncRobotClient._usable_chunk_size(actions) == expected
    assert "some series are shorter" in caplog.text


@pytest.mark.parametrize("action_id", [1, -1])
def test_only_consistent_steps_are_enqueued(action_id):
    from test_sync_client_async_fusion import _client

    client, _ = _client()
    actions = _actions(4, range(4), range(2))
    actions.id = action_id
    client._enqueue_action_chunk(actions)
    steps = [
        client._action_queue.get_nowait().payload["joint_states"]
        for _ in range(client._action_queue.qsize())
    ]
    assert [(s["position"], s["velocity"]) for s in steps] == [([0.0], [0.0]), ([1.0], [1.0])]
