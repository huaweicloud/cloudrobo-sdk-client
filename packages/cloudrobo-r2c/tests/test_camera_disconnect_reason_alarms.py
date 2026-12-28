"""Regression tests for camera disconnect alarm classification."""

from __future__ import annotations

import logging

import pytest
from cloudrobo_r2c.camera import camera_manager as camera_manager_module
from cloudrobo_r2c.camera import stream_publisher as stream_publisher_module
from cloudrobo_r2c.camera.camera_manager import CameraManager
from cloudrobo_r2c.camera.stream_publisher import StreamPublisher


class FakeDisconnectReason:
    UNKNOWN_REASON = 0
    CLIENT_INITIATED = 1
    DUPLICATE_IDENTITY = 2
    SERVER_SHUTDOWN = 3
    PARTICIPANT_REMOVED = 4
    ROOM_DELETED = 5
    STATE_MISMATCH = 6
    ROOM_CLOSED = 10
    CONNECTION_TIMEOUT = 14
    MEDIA_FAILURE = 15

    _NAMES = {
        UNKNOWN_REASON: "UNKNOWN_REASON",
        CLIENT_INITIATED: "CLIENT_INITIATED",
        DUPLICATE_IDENTITY: "DUPLICATE_IDENTITY",
        SERVER_SHUTDOWN: "SERVER_SHUTDOWN",
        PARTICIPANT_REMOVED: "PARTICIPANT_REMOVED",
        ROOM_DELETED: "ROOM_DELETED",
        STATE_MISMATCH: "STATE_MISMATCH",
        ROOM_CLOSED: "ROOM_CLOSED",
        CONNECTION_TIMEOUT: "CONNECTION_TIMEOUT",
        MEDIA_FAILURE: "MEDIA_FAILURE",
    }

    @classmethod
    def Name(cls, value):
        return cls._NAMES[int(value)]


def _make_manager(events, monkeypatch):
    monkeypatch.setattr(camera_manager_module, "event_manager", object())
    manager = CameraManager(session=object())
    manager._report_event = lambda *args, **kwargs: events.append(("event", args, kwargs))
    manager._report_alarm = lambda *args, **kwargs: events.append(("alarm", args, kwargs))
    manager._clear_alarm = lambda *args, **kwargs: events.append(("clear", args, kwargs))
    return manager


def test_participant_removed_is_not_reported_as_bitrate_exceeded(monkeypatch):
    monkeypatch.setattr(stream_publisher_module, "rtc", object())
    monkeypatch.setattr(
        stream_publisher_module,
        "DisconnectReason",
        FakeDisconnectReason,
    )
    events = []
    manager = _make_manager(events, monkeypatch)
    publisher = StreamPublisher(
        on_kicked=manager._on_kicked,
        on_disconnected=manager._on_wss_disconnected,
    )
    publisher._sources = {"front": object(), "wrist": object()}

    publisher._on_disconnected(FakeDisconnectReason.PARTICIPANT_REMOVED)

    alarm_types = [
        args[0] if args else kwargs.get("alarm_type")
        for kind, args, kwargs in events
        if kind == "alarm"
    ]
    event_codes = [kwargs["error_code"] for kind, _, kwargs in events if kind == "event"]
    assert alarm_types == ["PARTICIPANT_REMOVED"]
    assert "BITRATE_EXCEEDED" not in alarm_types
    assert event_codes == ["PARTICIPANT_REMOVED", "PARTICIPANT_REMOVED"]


@pytest.mark.parametrize(
    ("reason", "expected_alarm"),
    [
        (
            FakeDisconnectReason.DUPLICATE_IDENTITY,
            "DUPLICATE_IDENTITY",
        ),
        (FakeDisconnectReason.SERVER_SHUTDOWN, "SERVER_SHUTDOWN"),
        (FakeDisconnectReason.ROOM_DELETED, "ROOM_DELETED"),
        (FakeDisconnectReason.ROOM_CLOSED, "ROOM_CLOSED"),
        (FakeDisconnectReason.CONNECTION_TIMEOUT, "CONNECTION_TIMEOUT"),
        (FakeDisconnectReason.MEDIA_FAILURE, "MEDIA_FAILURE"),
    ],
)
def test_disconnect_reason_selects_matching_alarm(
    monkeypatch,
    reason,
    expected_alarm,
):
    monkeypatch.setattr(stream_publisher_module, "rtc", object())
    monkeypatch.setattr(
        stream_publisher_module,
        "DisconnectReason",
        FakeDisconnectReason,
    )
    events = []
    manager = _make_manager(events, monkeypatch)
    publisher = StreamPublisher(
        on_kicked=manager._on_kicked,
        on_disconnected=manager._on_wss_disconnected,
    )
    publisher._sources = {"front": object()}

    publisher._on_disconnected(reason)

    alarm_types = [
        args[0] if args else kwargs.get("alarm_type")
        for kind, args, kwargs in events
        if kind == "alarm"
    ]
    assert alarm_types == [expected_alarm]


def test_unknown_disconnect_reason_uses_wss_fallback(monkeypatch):
    monkeypatch.setattr(stream_publisher_module, "rtc", object())
    monkeypatch.setattr(
        stream_publisher_module,
        "DisconnectReason",
        FakeDisconnectReason,
    )
    events = []
    manager = _make_manager(events, monkeypatch)
    publisher = StreamPublisher(
        on_kicked=manager._on_kicked,
        on_disconnected=manager._on_wss_disconnected,
    )
    publisher._sources = {"front": object()}

    publisher._on_disconnected(FakeDisconnectReason.UNKNOWN_REASON)

    alarm_types = [
        args[0] if args else kwargs.get("alarm_type")
        for kind, args, kwargs in events
        if kind == "alarm"
    ]
    assert alarm_types == ["WSS_CONNECT_FAILED"]


def test_disconnect_reason_name_uses_enum_lookup(monkeypatch):
    monkeypatch.setattr(
        stream_publisher_module,
        "DisconnectReason",
        FakeDisconnectReason,
    )

    assert (
        stream_publisher_module.disconnect_reason_name(
            FakeDisconnectReason.PARTICIPANT_REMOVED
        )
        == "PARTICIPANT_REMOVED"
    )
    assert stream_publisher_module.disconnect_reason_name(None) == "UNKNOWN_REASON"
    assert (
        stream_publisher_module.disconnect_reason_name("DisconnectReason.Media_Failure")
        == "MEDIA_FAILURE"
    )


@pytest.mark.parametrize("error", [ValueError("unknown enum value"), KeyError(999)])
def test_disconnect_reason_name_logs_instead_of_swallowing(monkeypatch, caplog, error):
    """枚举解析失败时必须回退到原始值并记录日志，不能静默 pass（G.ERR.07）。"""

    class RaisingDisconnectReason:
        @classmethod
        def Name(cls, value):
            raise error

    monkeypatch.setattr(
        stream_publisher_module,
        "DisconnectReason",
        RaisingDisconnectReason,
    )

    with caplog.at_level(
        logging.DEBUG, logger=stream_publisher_module.logger.name
    ):
        assert stream_publisher_module.disconnect_reason_name(999) == "999"

    records = [
        record
        for record in caplog.records
        if record.name == stream_publisher_module.logger.name
    ]
    assert records, "枚举解析失败必须记录日志，不能静默忽略异常"
    assert any("DisconnectReason.Name" in record.getMessage() for record in records)
    assert any(record.exc_info for record in records)


def test_unknown_enum_value_falls_back_to_raw_value(monkeypatch):
    monkeypatch.setattr(
        stream_publisher_module,
        "DisconnectReason",
        FakeDisconnectReason,
    )

    # FakeDisconnectReason.Name 对未登记的枚举值抛 KeyError。
    assert stream_publisher_module.disconnect_reason_name(999) == "999"


def test_explicit_bitrate_reason_still_reports_bitrate_exceeded(monkeypatch):
    events = []
    manager = _make_manager(events, monkeypatch)

    manager._on_kicked(["front"], "BITRATE_EXCEEDED")

    alarms = [(args, kwargs) for kind, args, kwargs in events if kind == "alarm"]
    assert alarms[0][0][0] == "BITRATE_EXCEEDED"
    reported_events = [kwargs for kind, _, kwargs in events if kind == "event"]
    assert reported_events == [
        {
            "error_code": "BITRATE_EXCEEDED",
            "error_msg": "Push bitrate exceeded max_bitrate limit, removed by server",
        }
    ]


def test_reconnect_clears_alarm_with_original_reason(monkeypatch):
    events = []
    manager = _make_manager(events, monkeypatch)
    manager._schedule_recovery = lambda reason: None

    manager._on_wss_disconnected(["front"], "DUPLICATE_IDENTITY")
    manager._on_wss_reconnected(["front"])

    cleared = [args for kind, args, _ in events if kind == "clear"]
    assert cleared == [("DUPLICATE_IDENTITY",)]


def test_server_removal_alarm_is_cleared_with_original_reason(monkeypatch):
    events = []
    manager = _make_manager(events, monkeypatch)

    manager._on_kicked(["wrist", "front"], "PARTICIPANT_REMOVED")
    manager._clear_disconnect_alarms()

    cleared = [(args, kwargs) for kind, args, kwargs in events if kind == "clear"]
    assert cleared == [(("PARTICIPANT_REMOVED",), {"camera_id": "front,wrist"})]
