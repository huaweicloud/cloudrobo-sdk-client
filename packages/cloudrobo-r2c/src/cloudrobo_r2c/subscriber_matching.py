"""Topic-level "is anybody subscribed" signal, shared by forwarder and clients.

Every watcher here reports the same direction: whether a remote *subscriber*
currently matches a publisher we send on (Zenoh calls this publisher matching;
the signal is named subscriber matching after the side being observed).  No API
reports whether a remote publisher exists.

``R2CSession.watch_subscriber_matching(topic, callback)`` watches one topic on
a session's transport.  ``Forwarder.watch_subscriber_matching(callback)``
reports the same state per forwarded route as :class:`SubscriberMatching`.
That state reaches the robot in one of two ways:

* in-process forwarder: ``Forwarder.watch_subscriber_matching`` hands
  :class:`SubscriberMatching` events straight to a callback;
* standalone forwarder: ``Forwarder.start_subscriber_matching_relay`` publishes
  a JSON snapshot of every route on a reserved local topic, which the robot's
  main session subscribes to.

Standalone mode needs the relay because the robot's own publisher always
matches: the forwarder itself is subscribed to the robot's topic, so publisher
matching on the robot side alone cannot tell whether anybody downstream
consumes the frames.
"""

from __future__ import annotations

import json
from typing import Any, Iterable, List, NamedTuple, Optional, Tuple

# Reserved suffix under "<project_id>/<device_id>/" on the robot's local
# session; never part of a forwarded route.
FORWARDER_SUBSCRIBER_MATCHING_STATE_TOPIC_SUFFIX = "forwarder/subscriber_matching"

# A snapshot is republished at least this often so the receiver can tell a
# silent forwarder ("nobody subscribes") from a dead one.
FORWARDER_SUBSCRIBER_MATCHING_STATE_HEARTBEAT_S = 1.0

# A snapshot older than this is ignored: the forwarder is assumed to be gone
# and the receiver falls back to its own signal.
FORWARDER_SUBSCRIBER_MATCHING_STATE_TTL_S = 4.0

_SUBSCRIBER_MATCHING_STATE_VERSION = 1

_RouteKey = Tuple[str, str, str, str]


class SubscriberMatching(NamedTuple):
    """Subscriber-matching state of one route's send side (who consumes the output).

    ``from_*`` is where the forwarder receives frames and ``to_*`` is where it
    republishes them; ``matching`` is true while a remote subscriber consumes
    ``to_topic`` on ``to_session``.  Every route is treated alike: the signal
    is per direction and topic, not per topic kind.
    """

    from_session: str
    from_topic: str
    to_session: str
    to_topic: str
    matching: bool

    @property
    def key(self) -> _RouteKey:
        return (
            self.from_session,
            self.from_topic,
            self.to_session,
            self.to_topic,
        )


def forwarder_subscriber_matching_state_topic(project_id: str, device_id: str) -> str:
    """Local topic on which a standalone forwarder reports its route matching."""
    return f"{project_id}/{device_id}/{FORWARDER_SUBSCRIBER_MATCHING_STATE_TOPIC_SUFFIX}"


def encode_subscriber_matching_state(
    events: Iterable[SubscriberMatching],
) -> bytes:
    """Serialize a full snapshot of every watched route (UTF-8 JSON)."""
    return json.dumps(
        {
            "version": _SUBSCRIBER_MATCHING_STATE_VERSION,
            "events": [
                {
                    "from_session": event.from_session,
                    "from_topic": event.from_topic,
                    "to_session": event.to_session,
                    "to_topic": event.to_topic,
                    "matching": bool(event.matching),
                }
                for event in events
            ],
        }
    ).encode("utf-8")


def decode_subscriber_matching_state(payload: bytes) -> Optional[List[SubscriberMatching]]:
    """Parse a snapshot; ``None`` when it is malformed or of another version."""
    try:
        document = json.loads(payload)
    except (TypeError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(document, dict):
        return None
    if document.get("version") != _SUBSCRIBER_MATCHING_STATE_VERSION:
        return None
    raw_events = document.get("events")
    if not isinstance(raw_events, list):
        return None

    events: List[SubscriberMatching] = []
    for raw in raw_events:
        if not isinstance(raw, dict):
            return None
        matching = raw.get("matching")
        fields = (
            raw.get("from_session"),
            raw.get("from_topic"),
            raw.get("to_session"),
            raw.get("to_topic"),
        )
        if not isinstance(matching, bool) or not all(isinstance(value, str) for value in fields):
            return None
        events.append(SubscriberMatching(*fields, matching=matching))  # type: ignore[arg-type]
    return events


def observation_subscriber_matching_active(events: Iterable[Any], observation_topic: str) -> bool:
    """Whether any route that republishes ``observation_topic`` has a consumer.

    Routes are keyed by their *receive* topic, which is the topic the robot
    itself publishes on; the forwarder's send topic is a different name for
    the same stream.
    """
    for event in events:
        if getattr(event, "from_topic", None) == observation_topic and bool(
            getattr(event, "matching", False)
        ):
            return True
    return False


__all__ = [
    "FORWARDER_SUBSCRIBER_MATCHING_STATE_HEARTBEAT_S",
    "FORWARDER_SUBSCRIBER_MATCHING_STATE_TOPIC_SUFFIX",
    "FORWARDER_SUBSCRIBER_MATCHING_STATE_TTL_S",
    "SubscriberMatching",
    "decode_subscriber_matching_state",
    "encode_subscriber_matching_state",
    "forwarder_subscriber_matching_state_topic",
    "observation_subscriber_matching_active",
]
