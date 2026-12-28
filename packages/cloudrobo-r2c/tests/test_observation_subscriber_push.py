"""Immediate observation push when a new subscriber appears and the queue is empty."""

from __future__ import annotations

import threading
import time
from typing import Any, List, Optional

from cloudrobo_r2c.client.session import R2CSession
from cloudrobo_r2c.cloudroboclient import (
    _observation_subscriber_binder,
    _ObservationMatchingAggregator,
)
from cloudrobo_r2c.common.models import Actions
from cloudrobo_r2c.core.fusion import ScheduledActionStep
from cloudrobo_r2c.forwarder import (
    Forwarder,
    RouteSpec,
    SubscriberMatching,
    SubscriberMatchingRelay,
)
from cloudrobo_r2c.subscriber_matching import (
    FORWARDER_SUBSCRIBER_MATCHING_STATE_TTL_S,
    decode_subscriber_matching_state,
    encode_subscriber_matching_state,
    forwarder_subscriber_matching_state_topic,
)
from cloudrobo_r2c.sync_client import SyncRobotClient, _parse_runtime_scalars

_RELAY_TOPIC = "p/d/forwarder/subscriber_matching"


class _FakeSession:
    def __init__(self) -> None:
        self.published: List[Any] = []
        self.matching_callback = None
        self.matching_topic: Optional[str] = None

    @property
    def observation_topic(self) -> str:
        return f"{self.project_id}/{self.device_id}/inference/observations"

    def publish_observations(self, observation: Any) -> None:
        self.published.append(observation)

    def watch_subscriber_matching(self, topic: str, callback) -> None:
        self.matching_callback = callback
        self.matching_topic = topic
        callback(False)


class _StubAdapter:
    def __init__(self) -> None:
        self.sent: List[Any] = []

    def get_observation(self) -> dict:
        return {"raw": 1}

    def send_action(self, command: Any) -> None:
        self.sent.append(command)


class _StubTranslator:
    def device_to_r2c(self, raw: Any) -> dict:
        return {"id": 7, "x": raw["raw"]}

    def r2c_to_device(self, payload: Any) -> dict:
        return {"cmd": payload}


def _make_client(*, skip_initial_observations: int = 0, max_hz: float = 5.0) -> SyncRobotClient:
    session = _FakeSession()
    session.project_id = "p"
    session.device_id = "d"
    client = SyncRobotClient(
        session=session,
        hardware_adapter=_StubAdapter(),
        translator=_StubTranslator(),
        target_fps=30,
        skip_initial_observations=skip_initial_observations,
        observation_max_publish_hz=max_hz,
    )
    return client


def test_new_subscriber_empty_queue_publishes_immediately():
    client = _make_client()
    session = client.session

    client._on_observation_subscriber_change(True)
    assert client._pending_subscriber_push.is_set()

    client._check_and_publish()

    assert len(session.published) == 1
    assert client._awaiting_action.is_set()
    assert not client._pending_subscriber_push.is_set()


def test_new_subscriber_resets_timeout_backoff():
    """A subscriber appearing after idle timeouts starts a fresh cycle.

    Without the reset the observation pushed for it would inherit the
    accumulated backoff (up to action_response_timeout_s, e.g. 30s): if the
    cloud does not answer that first frame the client stays silent for the
    whole backoff, which looks like "observations no longer trigger
    inference".
    """
    client = _make_client()
    client.action_response_timeout_s = 30.0
    client._consecutive_timeouts = 4  # 3s -> 6s -> 12s -> 24s -> 30s (capped)
    assert client._effective_timeout == 30.0

    client._on_observation_subscriber_change(True)

    assert client._effective_timeout == client.action_response_timeout_initial_s
    assert client._pending_subscriber_push.is_set()


def test_new_subscriber_push_respects_max_hz():
    client = _make_client(max_hz=5.0)
    session = client.session

    client._on_observation_subscriber_change(True)
    client._check_and_publish()
    assert len(session.published) == 1

    # A second subscriber arrives right away; the 5 Hz gate blocks the push.
    client._on_observation_subscriber_change(True)
    client._check_and_publish()
    client._check_and_publish()
    assert len(session.published) == 1
    assert client._pending_subscriber_push.is_set()

    # Once the 0.2 s window has elapsed, the pending push goes out.
    client._last_observation_publish_monotonic = time.perf_counter() - 0.25
    client._check_and_publish()
    assert len(session.published) == 2
    assert not client._pending_subscriber_push.is_set()


def test_new_subscriber_does_not_bypass_nonempty_queue():
    client = _make_client()
    session = client.session
    client._action_queue.put(object())

    client._on_observation_subscriber_change(True)
    client._check_and_publish()
    assert len(session.published) == 0
    assert client._pending_subscriber_push.is_set()

    client._action_queue.get_nowait()
    client._check_and_publish()
    assert len(session.published) == 1
    assert not client._pending_subscriber_push.is_set()


def test_matching_false_does_not_schedule_push():
    client = _make_client()
    client._awaiting_action.set()
    client._on_observation_subscriber_change(False)
    assert not client._pending_subscriber_push.is_set()
    client._check_and_publish()
    assert len(client.session.published) == 0


def test_start_binds_listener_once(monkeypatch):
    client = _make_client()
    calls: List[Any] = []

    def _binder(callback):
        calls.append(callback)

    client.set_observation_subscriber_binder(_binder)
    client._bind_observation_subscriber_listener()
    client._bind_observation_subscriber_listener()
    assert len(calls) == 1

    client._bind_observation_subscriber_listener()
    assert len(calls) == 1


def test_start_uses_session_matching_by_default():
    client = _make_client()
    client._bind_observation_subscriber_listener()
    assert client.session.matching_callback is not None
    assert client.session.matching_topic == "p/d/inference/observations"


def test_runtime_parses_observation_max_publish_hz():
    parsed = _parse_runtime_scalars({"observation_max_publish_hz": 2.5}, 100)
    assert parsed["observation_max_publish_hz"] == 2.5
    assert _parse_runtime_scalars({}, 100)["observation_max_publish_hz"] == 5.0


class _RouteTransport:
    def __init__(self) -> None:
        self.subscriptions = []
        self.matching = []
        self.published = []

    def subscribe(self, topic: str, handler: Any) -> None:
        self.subscriptions.append((topic, handler))

    def publish(self, topic: str, payload: bytes) -> None:
        self.published.append((topic, payload))

    def watch_subscriber_matching(self, topic: str, callback: Any) -> None:
        self.matching.append((topic, callback))


class _FakePublisher:
    def __init__(self) -> None:
        self.matching = False
        self.listeners = []

    @property
    def matching_status(self):
        return type("Status", (), {"matching": self.matching})()

    def declare_matching_listener(self, callback):
        self.listeners.append(callback)

        class _Listener:
            def undeclare(self):
                pass

        return _Listener()


class _FakeZenohSession:
    def __init__(self) -> None:
        self.publishers = []

    def declare_publisher(self, topic_ref):
        pub = _FakePublisher()
        self.publishers.append((topic_ref, pub))
        return pub


def test_zenoh_transport_reports_publisher_matching():
    from cloudrobo_r2c.transport.zenoh import ZenohTransport

    transport = ZenohTransport()
    fake_session = _FakeZenohSession()
    transport._session = fake_session
    seen: List[bool] = []
    topic = "p/d/inference/observations"

    transport.watch_subscriber_matching(topic, seen.append)

    assert seen == [False]
    _, publisher = fake_session.publishers[0]
    publisher.matching = True
    publisher.listeners[0](type("Status", (), {"matching": True})())
    assert seen == [False, True]
    publisher.listeners[0](type("Status", (), {"matching": False})())
    assert seen == [False, True, False]

    transport.close()


def test_session_watch_subscriber_matching_passes_topic_through():
    transport = _RouteTransport()
    session = R2CSession(transport=transport, client_id="main", project_id="p", device_id="d")

    seen: List[bool] = []
    session.watch_subscriber_matching("p/d/event", seen.append)

    assert [topic for topic, _ in transport.matching] == ["p/d/event"]
    transport.matching[0][1](True)
    assert seen == [True]
    transport.matching[0][1](False)
    assert seen == [True, False]


def test_forwarder_reports_matching_for_a_single_route():
    main_transport = _RouteTransport()
    fwd_transport = _RouteTransport()
    main = R2CSession(transport=main_transport, client_id="main", project_id="p", device_id="d")
    fwd = R2CSession(transport=fwd_transport, client_id="fwd", project_id="p", device_id="d2")
    route = RouteSpec(
        from_topic="{project_id}/{device_id}/inference/observations",
        to_topic="{project_id}/{device_id}/inference/observations",
        from_session="main",
        to_session="fwd",
    )
    forwarder = Forwarder([route], {"main": main, "fwd": fwd})
    forwarder._start_route(route)

    seen: List[SubscriberMatching] = []
    forwarder.watch_subscriber_matching(seen.append)

    assert [topic for topic, _ in main_transport.matching] == []
    assert [topic for topic, _ in fwd_transport.matching] == ["p/d2/inference/observations"]
    fwd_transport.matching[0][1](True)
    assert seen == [
        SubscriberMatching(
            from_session="main",
            from_topic="p/d/inference/observations",
            to_session="fwd",
            to_topic="p/d2/inference/observations",
            matching=True,
        )
    ]


def _make_branched_forwarder():
    main_transport = _RouteTransport()
    transports = {"a": _RouteTransport(), "b": _RouteTransport()}
    main = R2CSession(transport=main_transport, client_id="main", project_id="p", device_id="d")
    sessions = {
        name: R2CSession(transport=transport, client_id=name, project_id="p", device_id=name)
        for name, transport in transports.items()
    }
    routes = [
        RouteSpec(
            from_topic="{project_id}/{device_id}/inference/observations",
            to_topic="{project_id}/{device_id}/inference/observations",
            from_session="main",
            to_session=name,
        )
        for name in sessions
    ]
    forwarder = Forwarder(routes, {"main": main, **sessions})
    for route in routes:
        forwarder._start_route(route)
    return forwarder, transports


def test_observation_subscriber_binder_or_serves_matching_across_branches():
    forwarder, transports = _make_branched_forwarder()
    seen: List[bool] = []
    _observation_subscriber_binder(forwarder, "p/d/inference/observations")(seen.append)

    # Each transport reports its initial state, which is "no subscriber".
    for transport in transports.values():
        assert len(transport.matching) == 1
        transport.matching[0][1](False)
    assert seen == []

    # The first branch gaining a subscriber is the rising edge.
    transports["a"].matching[0][1](True)
    assert seen == [True]
    transports["b"].matching[0][1](True)
    assert seen == [True]

    # One branch losing its subscriber is not the falling edge while the
    # other still consumes observations.
    transports["a"].matching[0][1](False)
    assert seen == [True]

    # Only the last branch losing its subscriber reports the consumer gone.
    transports["b"].matching[0][1](False)
    assert seen == [True, False]

    # A subscriber returning after that is a new rising edge.
    transports["a"].matching[0][1](True)
    assert seen == [True, False, True]


def _queue_steps(client: SyncRobotClient, count: int) -> List[Any]:
    steps = [object() for _ in range(count)]
    for step in steps:
        client._action_queue.put(step)
    return steps


def _drain(client: SyncRobotClient) -> List[Any]:
    drained = []
    while not client._action_queue.empty():
        drained.append(client._action_queue.get_nowait())
    return drained


def _step(action_id: int) -> ScheduledActionStep:
    return ScheduledActionStep(
        timestep=0,
        payload={"joint_states": {"position": [0.0]}},
        action_id=action_id,
    )


def _chunk(chunk_id: int, count: int = 2) -> Actions:
    return Actions.from_dict(
        {
            "timestamp": 0,
            "id": chunk_id,
            "chunk_size": count,
            "joint_states": {
                "names": ["j1"],
                "position": [[0.0] for _ in range(count)],
                "velocity": [],
                "torque": [],
            },
            "end_effector_states": {
                "names": [],
                "position": [],
                "velocity": [],
                "torque": [],
            },
            "end_effector_poses": {},
            "localization": {"odom_pose": [], "map_pose": []},
            "extensions": {},
        }
    )


def test_preemptive_chunk_steps_are_marked_standalone():
    client = _make_client()

    client._enqueue_preemptive_chunk(_chunk(-1))

    steps = _drain(client)
    assert [getattr(step, "action_id", 0) for step in steps] == [-1, -1]


def test_control_flow_chunk_steps_carry_action_id():
    client = _make_client()
    client._latest_observation_id = 0

    client._enqueue_action_chunk(_chunk(7))

    steps = _drain(client)
    assert [getattr(step, "action_id", 0) for step in steps] == [7, 7]


def test_consumer_gone_drops_control_flow_steps_and_keeps_standalone_actions():
    client = _make_client()
    normal = _queue_steps(client, 2)
    standalone_a = _step(-1)
    standalone_b = _step(-1)
    client._action_queue.put(standalone_a)
    client._action_queue.put(standalone_b)
    client._action_queue.put(normal[0])
    client._on_observation_subscriber_change(True)

    client._on_observation_subscriber_change(False)

    # Standalone (preemptive) actions are independent of the observation
    # control flow, so they stay queued in their original order; every
    # control-flow step is stale and dropped.
    assert _drain(client) == [standalone_a, standalone_b]
    # Leaving also cancels the immediate push that was still pending.
    assert not client._pending_subscriber_push.is_set()
    assert not client._awaiting_action.is_set()


def test_consumer_gone_keeps_awaiting_action_untouched():
    client = _make_client()
    session = client.session
    client._on_observation_subscriber_change(True)
    client._check_and_publish()
    assert len(session.published) == 1
    assert client._awaiting_action.is_set()
    _queue_steps(client, 2)

    client._on_observation_subscriber_change(False)

    # The response-timeout path keeps re-publishing observations, so a newly
    # started cloud flow still receives them.
    assert client._awaiting_action.is_set()
    # Control-flow steps in the queue are dropped.
    assert client._action_queue.qsize() == 0


def test_consumer_gone_without_prior_subscriber_keeps_queue():
    client = _make_client()
    steps = _queue_steps(client, 2)

    # The initial "no subscriber" report at startup is not a consumer leaving.
    client._on_observation_subscriber_change(False)

    assert _drain(client) == steps


def test_consumer_gone_with_empty_queue_is_noop():
    client = _make_client()
    client._on_observation_subscriber_change(True)
    client._on_observation_subscriber_change(False)

    assert client._action_queue.empty()
    assert not client._pending_subscriber_push.is_set()


def test_consumer_gone_only_trims_once_per_edge():
    client = _make_client()
    _queue_steps(client, 3)
    client._on_observation_subscriber_change(True)
    client._on_observation_subscriber_change(False)
    assert client._action_queue.qsize() == 0

    # New actions arrive from a flow that no longer has a subscriber; a
    # repeated "gone" report without a new subscriber must not touch them.
    _queue_steps(client, 2)
    client._on_observation_subscriber_change(False)
    assert client._action_queue.qsize() == 2


class _InitialStateTransport(_RouteTransport):
    def watch_subscriber_matching(self, topic: str, callback: Any) -> None:
        super().watch_subscriber_matching(topic, callback)
        callback(False)


class _NoMatchingTransport:
    def __init__(self) -> None:
        self.subscriptions = []
        self.published = []

    def subscribe(self, topic: str, handler: Any) -> None:
        self.subscriptions.append((topic, handler))


def _make_mixed_forwarder(transport_cls=_RouteTransport):
    main = R2CSession(transport=transport_cls(), client_id="main", project_id="p", device_id="d")
    fwd = R2CSession(transport=transport_cls(), client_id="fwd", project_id="p", device_id="d2")
    routes = [
        # Uplink: robot -> cloud.
        RouteSpec(
            from_topic="{project_id}/{device_id}/inference/observations",
            to_topic="{project_id}/{device_id}/inference/observations",
            from_session="main",
            to_session="fwd",
        ),
        RouteSpec(
            from_topic="{project_id}/{device_id}/event",
            to_topic="{project_id}/{device_id}/event",
            from_session="main",
            to_session="fwd",
        ),
        # Downlink: cloud -> robot.
        RouteSpec(
            from_topic="{project_id}/{device_id}/inference/actions",
            to_topic="{project_id}/{device_id}/inference/actions",
            from_session="fwd",
            to_session="main",
        ),
        # Same-session route (never watched).
        RouteSpec(
            from_topic="{project_id}/{device_id}/local_only",
            to_topic="{project_id}/{device_id}/local_only",
            from_session="main",
            to_session="main",
        ),
    ]
    forwarder = Forwarder(routes, {"main": main, "fwd": fwd})
    for route in routes:
        forwarder._start_route(route)
    return forwarder, main.transport, fwd.transport


def test_forwarder_watches_every_cross_session_route_by_direction():
    forwarder, main_transport, fwd_transport = _make_mixed_forwarder()
    seen: List[SubscriberMatching] = []
    forwarder.watch_subscriber_matching(seen.append)

    # Uplink routes are watched on the cloud session with its resolved topics.
    assert [topic for topic, _ in fwd_transport.matching] == [
        "p/d2/inference/observations",
        "p/d2/event",
    ]
    # Downlink routes are watched on the local session, not on the cloud one.
    assert [topic for topic, _ in main_transport.matching] == ["p/d/inference/actions"]
    # Same-session route never registers (forwarder's own subscription would
    # keep its publisher matching true).
    assert len(fwd_transport.matching) + len(main_transport.matching) == 3

    fwd_transport.matching[1][1](True)  # cloud subscribes to event
    main_transport.matching[0][1](True)  # a local process listens to actions
    assert seen == [
        SubscriberMatching(
            from_session="main",
            from_topic="p/d/event",
            to_session="fwd",
            to_topic="p/d2/event",
            matching=True,
        ),
        SubscriberMatching(
            from_session="fwd",
            from_topic="p/d2/inference/actions",
            to_session="main",
            to_topic="p/d/inference/actions",
            matching=True,
        ),
    ]


def test_forwarder_watches_unsubscribed_topics_without_special_casing():
    # A topic that is neither observations nor actions is treated like any
    # other: its subscriber change is reported with its own route/direction.
    forwarder, _main_transport, fwd_transport = _make_mixed_forwarder()
    seen: List[SubscriberMatching] = []
    forwarder.watch_subscriber_matching(seen.append)

    fwd_transport.matching[0][1](True)
    fwd_transport.matching[0][1](False)
    assert [entry.matching for entry in seen] == [True, False]
    assert seen[0].to_topic == "p/d2/inference/observations"
    assert seen[0].from_topic == "p/d/inference/observations"


def test_observation_subscriber_binder_ignores_other_topics():
    forwarder, main_transport, fwd_transport = _make_mixed_forwarder()
    seen: List[bool] = []
    _observation_subscriber_binder(forwarder, "p/d/inference/observations")(seen.append)

    # The binder keeps the generic per-route stream untouched.
    assert [topic for topic, _ in fwd_transport.matching] == [
        "p/d2/inference/observations",
        "p/d2/event",
    ]
    assert [topic for topic, _ in main_transport.matching] == ["p/d/inference/actions"]
    # Non-observation routes (event uplink, actions downlink) do not affect
    # the observation-only signal.
    main_transport.matching[0][1](True)
    fwd_transport.matching[1][1](True)
    assert seen == []
    fwd_transport.matching[0][1](True)
    assert seen == [True]
    fwd_transport.matching[0][1](False)
    assert seen == [True, False]


def test_observation_subscriber_binder_matches_exact_topic_only():
    main_transport = _RouteTransport()
    fwd_transport = _RouteTransport()
    main = R2CSession(transport=main_transport, client_id="main", project_id="p", device_id="d")
    fwd = R2CSession(transport=fwd_transport, client_id="fwd", project_id="p", device_id="d2")
    routes = [
        RouteSpec(
            from_topic="p/d/inference/observations",
            to_topic="p/d2/inference/observations",
            from_session="main",
            to_session="fwd",
        ),
        RouteSpec(
            # Same suffix but a different stream: must not feed the signal.
            from_topic="p/d/other/inference/observations",
            to_topic="p/d2/other/inference/observations",
            from_session="main",
            to_session="fwd",
        ),
    ]
    forwarder = Forwarder(routes, {"main": main, "fwd": fwd})
    for route in routes:
        forwarder._start_route(route)

    seen: List[bool] = []
    _observation_subscriber_binder(forwarder, "p/d/inference/observations")(seen.append)

    fwd_transport.matching[0][1](True)
    assert seen == [True]
    # The look-alike route is reported by the forwarder but ignored by the
    # observation binder because its source topic differs.
    fwd_transport.matching[1][1](True)
    assert seen == [True]
    fwd_transport.matching[1][1](False)
    assert seen == [True]
    fwd_transport.matching[0][1](False)
    assert seen == [True, False]


def test_general_matching_reports_initial_state_with_route_direction():
    forwarder, _main_transport, fwd_transport = _make_mixed_forwarder(_InitialStateTransport)
    seen: List[SubscriberMatching] = []
    forwarder.watch_subscriber_matching(seen.append)

    initial = [entry for entry in seen if not entry.matching]
    assert {(e.from_session, e.to_session, e.to_topic) for e in initial} == {
        ("main", "fwd", "p/d2/inference/observations"),
        ("main", "fwd", "p/d2/event"),
        ("fwd", "main", "p/d/inference/actions"),
    }
    fwd_transport.matching[0][1](True)
    assert seen[-1].matching is True
    assert seen[-1].to_topic == "p/d2/inference/observations"


def test_general_matching_skips_transport_without_matching_support():
    forwarder, main_transport, fwd_transport = _make_mixed_forwarder(_NoMatchingTransport)
    seen: List[SubscriberMatching] = []
    forwarder.watch_subscriber_matching(seen.append)

    # No exception, nothing reported; receive-side subscriptions still wired
    # (three robot-side routes plus one cloud-side route).
    assert seen == []
    assert len(main_transport.subscriptions) == 3
    assert len(fwd_transport.subscriptions) == 1


# ── standalone forwarder: reporting subscribers back to the robot ────────


class _LocalTransport:
    """Transport of the robot's own session in a separate process."""

    def __init__(self) -> None:
        self.subscriptions = []

    def subscribe(self, topic: str, handler: Any) -> None:
        self.subscriptions.append((topic, handler))


def _make_robot_client() -> SyncRobotClient:
    client = _make_client()
    client.session.transport = _LocalTransport()
    client._bind_observation_subscriber_listener()
    return client


def _deliver_snapshot(client: SyncRobotClient, transport, count: int) -> List[SubscriberMatching]:
    """Wait until the relay has published ``count`` snapshots, deliver the latest."""
    deadline = time.monotonic() + 2.0
    while len(transport.published) < count and time.monotonic() < deadline:
        time.sleep(0.005)
    assert len(transport.published) >= count
    topic, payload = transport.published[-1]
    assert topic == _RELAY_TOPIC
    for subscribed, handler in client.session.transport.subscriptions:
        if subscribed == topic:
            handler(payload)
    return decode_subscriber_matching_state(payload) or []


def test_robot_subscribes_to_forwarder_reports_by_default():
    client = _make_robot_client()
    topics = [topic for topic, _ in client.session.transport.subscriptions]
    assert topics == [_RELAY_TOPIC]
    assert _RELAY_TOPIC == forwarder_subscriber_matching_state_topic("p", "d")


def test_standalone_forwarder_relay_publishes_route_states_on_change():
    forwarder, main_transport, fwd_transport = _make_mixed_forwarder()
    forwarder.start_subscriber_matching_relay(forwarder._sessions["main"])
    try:
        # Published right away so a robot that (re)starts learns the current
        # state without waiting for a change.  _RouteTransport reports no
        # initial matching, so this first snapshot lists no route yet.
        assert _deliver_snapshot(_make_robot_client(), main_transport, 1) == []

        fwd_transport.matching[0][1](True)  # cloud subscribes to observations
        main_transport.matching[0][1](False)  # local process leaves actions
        states = _deliver_snapshot(_make_robot_client(), main_transport, 2)
        assert sorted(states) == sorted(
            [
                SubscriberMatching(
                    "main",
                    "p/d/inference/observations",
                    "fwd",
                    "p/d2/inference/observations",
                    True,
                ),
                SubscriberMatching(
                    "fwd",
                    "p/d2/inference/actions",
                    "main",
                    "p/d/inference/actions",
                    False,
                ),
            ]
        )
    finally:
        forwarder.close()
    assert forwarder._matching_relay is None


def test_relay_heartbeats_and_survives_a_failing_publish():
    forwarder, main_transport, fwd_transport = _make_mixed_forwarder()
    relay = forwarder.start_subscriber_matching_relay(forwarder._sessions["main"])
    relay._heartbeat_s = 0.02
    try:
        # Nothing changed, yet the snapshot is repeated so the robot can tell
        # a silent forwarder from a dead one.
        assert len(_deliver_snapshot(_make_robot_client(), main_transport, 3)) == 0

        # A publish that raises (session gone) is logged, not fatal.
        working_publish = main_transport.publish

        def _failing_publish(topic: str, payload: bytes) -> None:
            raise RuntimeError("session closed")

        main_transport.publish = _failing_publish
        fwd_transport.matching[0][1](True)
        time.sleep(0.1)
        assert relay.running

        main_transport.publish = working_publish
        states = _deliver_snapshot(_make_robot_client(), main_transport, 5)
        assert [state.matching for state in states] == [True]
    finally:
        forwarder.close()
    assert not relay.running


def test_relay_stays_silent_when_no_route_can_report():
    forwarder, main_transport, _fwd_transport = _make_mixed_forwarder(_NoMatchingTransport)
    relay = forwarder.start_subscriber_matching_relay(forwarder._sessions["main"])
    try:
        # "Nothing watched" must not be published as "nobody subscribes": the
        # robot would otherwise stop pushing observations for good.
        assert main_transport.published == []
        assert not relay.running
    finally:
        forwarder.close()


def test_robot_follows_the_forwarder_report_over_its_own_matching():
    client = _make_robot_client()
    session = client.session
    # The robot's own publisher always matches: the forwarder is subscribed.
    client._on_self_observation_matching(True)
    assert client._effective_observation_subscriber_active
    assert client._pending_subscriber_push.is_set()

    forwarder, main_transport, fwd_transport = _make_mixed_forwarder()
    forwarder.start_subscriber_matching_relay(forwarder._sessions["main"])
    try:
        # A fresh report says nobody consumes observations behind the
        # forwarder: the stale push is cancelled and the backlog dropped.
        _queue_steps(client, 3)
        _deliver_snapshot(client, main_transport, 1)
        assert not client._effective_observation_subscriber_active
        assert not client._pending_subscriber_push.is_set()
        assert client._action_queue.qsize() == 0

        # A cloud subscriber appears on the forwarder's send side: that is
        # the rising edge the robot itself can never see.
        fwd_transport.matching[0][1](True)
        _deliver_snapshot(client, main_transport, 2)
        assert client._effective_observation_subscriber_active
        assert client._pending_subscriber_push.is_set()
        client._check_and_publish()
        assert len(session.published) == 1

        # Other routes (event uplink, actions downlink) do not move it.
        fwd_transport.matching[1][1](True)
        main_transport.matching[0][1](True)
        _deliver_snapshot(client, main_transport, 3)
        assert client._effective_observation_subscriber_active
        fwd_transport.matching[0][1](False)
        _deliver_snapshot(client, main_transport, 4)
        assert not client._effective_observation_subscriber_active
    finally:
        forwarder.close()


def test_stale_forwarder_report_falls_back_to_the_robot_own_matching():
    client = _make_robot_client()
    client._on_self_observation_matching(True)
    client._on_forwarder_subscriber_matching_state(encode_subscriber_matching_state([]))
    assert not client._effective_observation_subscriber_active

    # The forwarder went silent (crashed, or stopped reporting).  Its last
    # word expires; the control loop notices on its next tick.
    client._forwarder_subscriber_matching_last_seen = (
        time.monotonic() - FORWARDER_SUBSCRIBER_MATCHING_STATE_TTL_S - 1.0
    )
    client._check_and_publish()
    # Own matching says "subscribed", which is a rising edge again: the
    # observation that was waiting for a subscriber goes straight out.
    assert client._effective_observation_subscriber_active
    assert len(client.session.published) == 1


def test_unreadable_or_foreign_report_is_ignored():
    client = _make_robot_client()
    client._on_self_observation_matching(True)
    for payload in (
        b"",
        b"not json",
        b'{"version": 2, "events": []}',
        b'{"version": 1, "events": [{"matching": "yes"}]}',
        b'{"version": 1, "events": [null]}',
        b"\xff\xfe",
    ):
        client._on_forwarder_subscriber_matching_state(payload)
        assert client._forwarder_subscriber_matching_last_seen is None
        assert client._effective_observation_subscriber_active


def test_matching_state_round_trip_keeps_every_field():
    events = [
        SubscriberMatching(
            "main", "p/d/inference/observations", "fwd", "p/d2/inference/observations", True
        ),
        SubscriberMatching("fwd", "p/d2/inference/actions", "main", "p/d/inference/actions", False),
    ]
    assert decode_subscriber_matching_state(encode_subscriber_matching_state(events)) == events


def test_cli_starts_the_relay_and_stops_it_on_exit(monkeypatch):
    from cloudrobo_r2c import forwarder as forwarder_module

    forwarder, main_transport, _fwd_transport = _make_mixed_forwarder()
    closed = []
    original_close = forwarder.close
    forwarder.close = lambda: (closed.append(True), original_close())
    relays: List[Any] = []
    original_start = forwarder.start_subscriber_matching_relay

    def _record_relay(session: Any) -> Any:
        relay = original_start(session)
        relays.append(relay)
        return relay

    forwarder.start_subscriber_matching_relay = _record_relay
    sessions = forwarder._sessions
    monkeypatch.setattr(forwarder_module, "parse_forwarder_config", lambda _path: object())
    monkeypatch.setattr(forwarder_module, "open_forwarder_sessions", lambda *_a, **_k: sessions)
    monkeypatch.setattr(forwarder_module, "start_forwarder", lambda *_a, **_k: forwarder)

    def _interrupt() -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(forwarder_module, "_cli_wait_for_interrupt", _interrupt)
    monkeypatch.setattr("os.path.exists", lambda _path: False)
    for session in sessions.values():
        session.close = lambda: None

    assert forwarder_module.main(["--config", "x.yaml"]) == 0

    # The report goes out on the forwarder's local ("main") session.
    assert [topic for topic, _ in main_transport.published] == [_RELAY_TOPIC]
    assert closed == [True]
    assert len(relays) == 1
    assert not relays[0].running


def test_relay_class_does_not_take_over_forwarder_methods():
    # ``_rewrite_source`` is the last method of ``Forwarder``; a class pasted in
    # before it silently moves it (and the route rewrite) onto that class.
    assert isinstance(Forwarder.__dict__["_rewrite_source"], staticmethod)
    assert "_rewrite_source" not in SubscriberMatchingRelay.__dict__


def _make_async_client() -> SyncRobotClient:
    session = _FakeSession()
    session.project_id = "p"
    session.device_id = "d"
    return SyncRobotClient(
        session=session,
        hardware_adapter=_StubAdapter(),
        translator=_StubTranslator(),
        target_fps=30,
        skip_initial_observations=0,
        observation_max_publish_hz=0.0,
        publish_trigger_threshold=1,
        fusion_strategy="weighted_average",
        state_types=["joint_angle"],
        dry_run=True,
    )


def _start_control_loop(client: SyncRobotClient) -> threading.Thread:
    # ``start()`` also subscribes to actions, which ``_FakeSession`` cannot do.
    client._running.set()
    client._bind_observation_subscriber_listener()
    thread = threading.Thread(target=client._control_loop, daemon=True)
    thread.start()
    return thread


def test_concurrent_matching_and_action_pressure_does_not_deadlock():
    # ``_matching_lock`` nests ``_action_state_lock`` when a subscriber edge
    # trims the queue, while the control loop and the action path take
    # ``_action_state_lock`` on their own.  Hammer every entry point from
    # several threads; a lock-order inversion blocks one of them for good.
    plain = _make_client(max_hz=0.0)
    plain.dry_run = True
    fused = _make_async_client()
    assert fused._async_enabled
    control_threads = [_start_control_loop(plain), _start_control_loop(fused)]
    aggregator = _ObservationMatchingAggregator(
        fused.session.observation_topic, fused._on_observation_subscriber_change
    )

    def _report(active: bool) -> SubscriberMatching:
        return SubscriberMatching(
            "main", fused.session.observation_topic, "cloud", "cloud/obs", active
        )

    def _snapshot(active: bool) -> bytes:
        return encode_subscriber_matching_state(
            [
                SubscriberMatching(
                    "main", plain.session.observation_topic, "cloud", "cloud/obs", active
                )
            ]
        )

    stop = threading.Event()

    def _flip_matching() -> None:
        active = False
        while not stop.is_set():
            active = not active
            plain._on_self_observation_matching(active)
            aggregator.update(_report(active))

    def _flip_forwarder_report() -> None:
        while not stop.is_set():
            plain._on_forwarder_subscriber_matching_state(_snapshot(True))
            plain._on_forwarder_subscriber_matching_state(_snapshot(False))

    def _flood_actions() -> None:
        index = 0
        while not stop.is_set():
            for client in (plain, fused):
                client._enqueue_action_chunk(_chunk(index % 3))
                client._enqueue_preemptive_chunk(_chunk(-1))
            index += 1

    def _toggle_pause() -> None:
        while not stop.is_set():
            for client in (plain, fused):
                client._toggle_pause_and_reset_flow()
                client._toggle_pause_and_reset_flow()

    workers = [
        threading.Thread(target=_flip_matching, daemon=True),
        threading.Thread(target=_flip_forwarder_report, daemon=True),
        threading.Thread(target=_flood_actions, daemon=True),
        threading.Thread(target=_toggle_pause, daemon=True),
    ]
    rounds = 0
    try:
        for worker in workers:
            worker.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            for client in (plain, fused):
                aggregator.update(_report(True))
                client._on_self_observation_matching(True)
                client._on_forwarder_subscriber_matching_state(_snapshot(True))
                client._recompute_observation_subscriber()
                client._enqueue_action_chunk(_chunk(0))
                client._enqueue_preemptive_chunk(_chunk(-1))
                client._toggle_pause_and_reset_flow()
                client._toggle_pause_and_reset_flow()
                client._check_and_publish()
                client._publish_latest_observation()
                aggregator.update(_report(False))
                client._on_self_observation_matching(False)
                client._on_forwarder_subscriber_matching_state(_snapshot(False))
            rounds += 1
            time.sleep(0.01)
    finally:
        stop.set()
        for client in (plain, fused):
            client._stop_requested.set()
            client._running.clear()

    for thread in workers + control_threads:
        thread.join(timeout=5.0)
    assert not any(thread.is_alive() for thread in workers + control_threads)
    assert rounds > 0
    assert len(plain.session.published) + len(fused.session.published) > 0
    # Both control loops kept applying action steps (initial value is -1).
    assert plain.latest_action_timestep >= 0
    assert fused.latest_action_timestep >= 0
