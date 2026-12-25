"""Immediate observation push when a new subscriber appears and the queue is empty."""

from __future__ import annotations

import time
from typing import Any, List, Optional

from cloudrobo_r2c.client.session import R2CSession
from cloudrobo_r2c.cloudroboclient import _observation_subscriber_binder
from cloudrobo_r2c.forwarder import Forwarder, RouteSpec, SubscriberMatching
from cloudrobo_r2c.sync_client import SyncRobotClient, _parse_runtime_scalars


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

    def subscribe_publisher_matching(self, topic: str, callback) -> None:
        self.matching_callback = callback
        self.matching_topic = topic
        callback(False)


class _StubAdapter:
    def get_observation(self) -> dict:
        return {"raw": 1}


class _StubTranslator:
    def device_to_r2c(self, raw: Any) -> dict:
        return {"id": 7, "x": raw["raw"]}


def _make_client(
    *, skip_initial_observations: int = 0, max_hz: float = 5.0
) -> SyncRobotClient:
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

    def subscribe(self, topic: str, handler: Any) -> None:
        self.subscriptions.append((topic, handler))

    def subscribe_publisher_matching(self, topic: str, callback: Any) -> None:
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

    transport.subscribe_publisher_matching(topic, seen.append)

    assert seen == [False]
    _, publisher = fake_session.publishers[0]
    publisher.matching = True
    publisher.listeners[0](type("Status", (), {"matching": True})())
    assert seen == [False, True]
    publisher.listeners[0](type("Status", (), {"matching": False})())
    assert seen == [False, True, False]

    transport.close()


def test_session_subscribe_publisher_matching_passes_topic_through():
    transport = _RouteTransport()
    session = R2CSession(
        transport=transport, client_id="main", project_id="p", device_id="d"
    )

    seen: List[bool] = []
    session.subscribe_publisher_matching("p/d/event", seen.append)

    assert [topic for topic, _ in transport.matching] == ["p/d/event"]
    transport.matching[0][1](True)
    assert seen == [True]
    transport.matching[0][1](False)
    assert seen == [True, False]


def test_forwarder_reports_matching_for_a_single_route():
    main_transport = _RouteTransport()
    fwd_transport = _RouteTransport()
    main = R2CSession(
        transport=main_transport, client_id="main", project_id="p", device_id="d"
    )
    fwd = R2CSession(
        transport=fwd_transport, client_id="fwd", project_id="p", device_id="d2"
    )
    route = RouteSpec(
        from_topic="{project_id}/{device_id}/inference/observations",
        to_topic="{project_id}/{device_id}/inference/observations",
        from_session="main",
        to_session="fwd",
    )
    forwarder = Forwarder([route], {"main": main, "fwd": fwd})
    forwarder._start_route(route)

    seen: List[SubscriberMatching] = []
    forwarder.subscribe_subscriber_matching(seen.append)

    assert [topic for topic, _ in main_transport.matching] == []
    assert [topic for topic, _ in fwd_transport.matching] == [
        "p/d2/inference/observations"
    ]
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
    main = R2CSession(
        transport=main_transport, client_id="main", project_id="p", device_id="d"
    )
    sessions = {
        name: R2CSession(
            transport=transport, client_id=name, project_id="p", device_id=name
        )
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
    _observation_subscriber_binder(
        forwarder, "p/d/inference/observations"
    )(seen.append)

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


def test_consumer_gone_keeps_next_step_and_drops_backlog():
    client = _make_client()
    steps = _queue_steps(client, 3)
    client._on_observation_subscriber_change(True)

    client._on_observation_subscriber_change(False)

    # The step about to execute survives; only the stale backlog is dropped.
    assert _drain(client) == steps[:1]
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
    assert client._action_queue.qsize() == 1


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
    assert client._action_queue.qsize() == 1

    # New actions arrive from a flow that no longer has a subscriber; a
    # repeated "gone" report without a new subscriber must not touch them.
    _queue_steps(client, 2)
    client._on_observation_subscriber_change(False)
    assert client._action_queue.qsize() == 3


class _InitialStateTransport(_RouteTransport):
    def subscribe_publisher_matching(self, topic: str, callback: Any) -> None:
        super().subscribe_publisher_matching(topic, callback)
        callback(False)


class _NoMatchingTransport:
    def __init__(self) -> None:
        self.subscriptions = []

    def subscribe(self, topic: str, handler: Any) -> None:
        self.subscriptions.append((topic, handler))


def _make_mixed_forwarder(transport_cls=_RouteTransport):
    main = R2CSession(
        transport=transport_cls(), client_id="main", project_id="p", device_id="d"
    )
    fwd = R2CSession(
        transport=transport_cls(), client_id="fwd", project_id="p", device_id="d2"
    )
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
    forwarder.subscribe_subscriber_matching(seen.append)

    # Uplink routes are watched on the cloud session with its resolved topics.
    assert [topic for topic, _ in fwd_transport.matching] == [
        "p/d2/inference/observations",
        "p/d2/event",
    ]
    # Downlink routes are watched on the local session, not on the cloud one.
    assert [topic for topic, _ in main_transport.matching] == [
        "p/d/inference/actions"
    ]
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
    forwarder.subscribe_subscriber_matching(seen.append)

    fwd_transport.matching[0][1](True)
    fwd_transport.matching[0][1](False)
    assert [entry.matching for entry in seen] == [True, False]
    assert seen[0].to_topic == "p/d2/inference/observations"
    assert seen[0].from_topic == "p/d/inference/observations"


def test_observation_subscriber_binder_ignores_other_topics():
    forwarder, main_transport, fwd_transport = _make_mixed_forwarder()
    seen: List[bool] = []
    _observation_subscriber_binder(
        forwarder, "p/d/inference/observations"
    )(seen.append)

    # The binder keeps the generic per-route stream untouched.
    assert [topic for topic, _ in fwd_transport.matching] == [
        "p/d2/inference/observations",
        "p/d2/event",
    ]
    assert [topic for topic, _ in main_transport.matching] == [
        "p/d/inference/actions"
    ]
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
    main = R2CSession(
        transport=main_transport, client_id="main", project_id="p", device_id="d"
    )
    fwd = R2CSession(
        transport=fwd_transport, client_id="fwd", project_id="p", device_id="d2"
    )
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
    _observation_subscriber_binder(
        forwarder, "p/d/inference/observations"
    )(seen.append)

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
    forwarder, _main_transport, fwd_transport = _make_mixed_forwarder(
        _InitialStateTransport
    )
    seen: List[SubscriberMatching] = []
    forwarder.subscribe_subscriber_matching(seen.append)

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
    forwarder, main_transport, fwd_transport = _make_mixed_forwarder(
        _NoMatchingTransport
    )
    seen: List[SubscriberMatching] = []
    forwarder.subscribe_subscriber_matching(seen.append)

    # No exception, nothing reported; receive-side subscriptions still wired
    # (three robot-side routes plus one cloud-side route).
    assert seen == []
    assert len(main_transport.subscriptions) == 3
    assert len(fwd_transport.subscriptions) == 1
