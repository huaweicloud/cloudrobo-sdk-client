"""Regression tests for camera-streaming disconnect recovery.

Covers the server feature where the LiveKit ``url`` carried by CAMERA_START /
RTC_TOKEN_RENEW may rotate: after a permanent wss disconnect the SDK must
rebuild the connection with the *latest* url+token, requesting a renewal when
the cached credentials no longer connect.
"""

from __future__ import annotations

import asyncio
import base64
import json

import pytest

from cloudrobo_r2c.camera import camera_manager as camera_manager_module
from cloudrobo_r2c.camera.camera_manager import CameraManager
from cloudrobo_r2c.camera.stream_publisher import redact_url
from cloudrobo_r2c.common.models import CameraCommand


def _jwt(jti: str) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"jti": jti}).encode()
    ).decode().rstrip("=")
    return f"header.{payload}.signature"


class FakeTransport:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload):
        self.published.append((topic, payload))


class FakeSession:
    project_id = "project"
    device_id = "device"

    def __init__(self):
        self.transport = FakeTransport()


class FakeStreamPublisher:
    """Records connect URL/token; fails for URLs starting with wss://old."""

    instances = []

    def __init__(self, max_framerate=20, max_bitrate=0, **kwargs):
        self.connected = False
        self.disconnected = False
        self.published = []
        self.sources = {}
        self.connect_calls = []
        FakeStreamPublisher.instances.append(self)

    async def connect(self, url, token, room):
        self.connect_calls.append((url, token, room))
        if url.startswith("wss://old"):
            raise RuntimeError("stale url")
        self.connected = True

    async def disconnect(self):
        self.connected = False
        self.disconnected = True

    async def create_and_publish_track(self, camera_id, width=0, height=0):
        self.published.append(camera_id)
        self.sources[camera_id] = object()

    async def unpublish_track(self, camera_id):
        pass

    def video_source(self, camera_id):
        return self.sources[camera_id]


class FakeRenewal:
    def __init__(self, *args, **kwargs):
        self.started = None
        self.stopped = False
        self._jwt = None

    @property
    def current_jwt(self):
        return self._jwt

    def start(self, jwt, expires_in, renewal_before, camera_id):
        self._jwt = jwt
        self.started = {
            "jwt": jwt,
            "expires_in": expires_in,
            "renewal_before": renewal_before,
            "camera_id": camera_id,
        }

    def stop(self):
        self.stopped = True
        self._jwt = None

    def on_token_renewed(self, jwt, expires_in, renewal_before):
        self._jwt = jwt


class FakeFrameSource:
    def get_latest_frame(self, key):
        return None

    def get_latest_timestamp(self, key):
        return 0.0


def make_manager(**cfg):
    base = {
        "camera_device_map": {"front": "/dev/video0"},
        "reconnect_grace_s": 0,
        "reconnect_initial_backoff_s": 0.01,
        "reconnect_max_backoff_s": 0.02,
        "reconnect_credential_timeout_s": 0.05,
        "reconnect_max_duration_s": 0,
    }
    base.update(cfg)
    manager = CameraManager(
        session=FakeSession(),
        frame_source=FakeFrameSource(),
        camera_streaming_cfg=base,
    )
    events = []
    manager._report_event = lambda *args, **kwargs: events.append((args, kwargs))
    manager._report_alarm = lambda *args, **kwargs: events.append((args, kwargs))
    manager._clear_alarm = lambda *args, **kwargs: events.append(
        ("clear", args, kwargs)
    )
    manager._ensure_loop = lambda: None
    started_captures = []
    manager._start_camera_capture = lambda camera_id: started_captures.append(
        camera_id
    )
    manager.started_captures = started_captures
    return manager


def make_cmd(token="token", url="wss://livekit", room="room"):
    return CameraCommand.from_dict(
        {
            "command": "CAMERA_START",
            "camera_id": "all",
            "token": token,
            "url": url,
            "room": room,
            "expires_in": 3600,
            "renewal_before": 600,
        }
    )


@pytest.fixture(autouse=True)
def _isolate_publishers(monkeypatch):
    FakeStreamPublisher.instances = []
    monkeypatch.setattr(
        camera_manager_module, "StreamPublisher", FakeStreamPublisher
    )
    monkeypatch.setattr(
        camera_manager_module, "JwtRenewalManager", FakeRenewal
    )


def test_redact_url_masks_access_token():
    redacted = redact_url("wss://rtc.example/rtc?access_token=secret&room=r1")
    assert "secret" not in redacted
    assert "access_token=REDACTED" in redacted
    assert "room=r1" in redacted


def test_endpoint_key_ignores_rotating_token_query():
    from cloudrobo_r2c.camera.stream_publisher import endpoint_key

    assert endpoint_key("wss://rtc.example/rtc?access_token=a") == endpoint_key(
        "wss://rtc.example/rtc?access_token=b"
    )
    assert endpoint_key("wss://rtc.example/rtc") != endpoint_key(
        "wss://other.example/rtc"
    )


def test_request_latest_credentials_publishes_renew_request():
    manager = make_manager()
    manager._current_jwt = _jwt("jti-1")

    assert manager._request_latest_credentials("all") is True

    published = manager._session.transport.published
    assert len(published) == 1
    topic, payload = published[0]
    assert topic.endswith("/device/token_renew_request")
    assert payload


def test_token_renew_updates_url_token_and_seq():
    manager = make_manager()
    manager._current_url = "wss://old"
    manager._current_jwt = _jwt("old-jti")
    seq_before = manager._credential_seq

    manager.on_token_renewed(
        make_cmd(
            token=_jwt("new-jti"),
            url="wss://rotated",
            room="room-2",
        )
    )

    assert manager._current_url == "wss://rotated"
    assert manager._current_jwt == _jwt("new-jti")
    assert manager._current_room == "room-2"
    assert manager._current_expires_in == 3600
    assert manager._current_renewal_before == 600
    assert manager._credential_seq == seq_before + 1


def test_wss_disconnected_schedules_recovery():
    manager = make_manager()
    calls = []
    manager._schedule_recovery = lambda reason: calls.append(reason)

    manager._on_wss_disconnected(["front"])

    assert calls == ["wss-disconnected"]


def test_idempotent_start_still_caches_rotated_credentials(monkeypatch):
    manager = make_manager()
    publisher = FakeStreamPublisher()
    publisher.connected = True
    manager._publisher = publisher
    manager._active_cameras.add("front")
    manager._current_url = "wss://old"
    manager._current_jwt = _jwt("old-jti")

    submitted = []
    monkeypatch.setattr(
        camera_manager_module.asyncio,
        "run_coroutine_threadsafe",
        lambda coro, loop: (submitted.append(coro), coro.close()),
    )

    manager.start_streaming(
        make_cmd(token=_jwt("new-jti"), url="wss://rotated")
    )

    # 幂等返回 ALREADY_ACTIVE，但新 URL/token 已缓存供后续重连使用
    assert submitted == []
    assert manager._current_url == "wss://rotated"
    assert manager._current_jwt == _jwt("new-jti")


def test_camera_start_during_recovery_takes_precedence(monkeypatch):
    manager = make_manager()
    manager._publisher = FakeStreamPublisher()
    manager._active_cameras.add("front")
    manager._recovering = True
    manager._recovery_generation = 1
    manager._current_url = "wss://old"
    manager._current_jwt = _jwt("old-jti")

    submitted = []
    monkeypatch.setattr(
        camera_manager_module.asyncio,
        "run_coroutine_threadsafe",
        lambda coro, loop: (submitted.append(coro), coro.close()),
    )

    manager.start_streaming(
        make_cmd(token=_jwt("new-jti"), url="wss://rotated")
    )

    # 不按幂等短路：取消自愈并以新指令重新启动
    assert len(submitted) == 1
    assert manager._recovery_generation == 2
    assert manager._recovery_cancel.is_set()
    assert manager._pending_cameras == {"front"}
    assert manager._active_cameras == set()
    assert manager._current_url == "wss://rotated"


def test_camera_stop_cancels_recovery(monkeypatch):
    manager = make_manager()
    manager._publisher = FakeStreamPublisher()
    manager._active_cameras.add("front")
    manager._recovering = True
    manager._recovery_generation = 1

    submitted = []
    monkeypatch.setattr(
        camera_manager_module.asyncio,
        "run_coroutine_threadsafe",
        lambda coro, loop: (submitted.append(coro), coro.close()),
    )

    manager.stop_streaming(
        CameraCommand.from_dict({"command": "CAMERA_STOP", "camera_id": "all"})
    )

    assert manager._recovery_generation == 2
    assert manager._recovery_cancel.is_set()
    assert len(submitted) == 1  # _do_stop_streaming 仍然调度


def test_recovery_uses_url_rotated_before_disconnect():
    manager = make_manager()
    manager._publisher = FakeStreamPublisher()
    manager._active_cameras.add("front")
    # RTC_TOKEN_RENEW 在断连前已带来新 URL → 重连第一次尝试即用新 URL
    manager._current_url = "wss://rotated"
    manager._current_jwt = _jwt("new-jti")
    manager._current_room = "room"
    manager._recovery_generation = 1

    asyncio.run(manager._do_recover_streaming(1))

    connected = [p for p in FakeStreamPublisher.instances if p.connect_calls]
    assert connected[0].connect_calls[0][0] == "wss://rotated"
    assert manager._publisher.connected is True
    assert manager._publisher.published == ["front"]
    assert manager.started_captures == ["front"]
    assert manager._active_cameras == {"front"}


def test_recovery_requests_renewal_when_cached_url_fails():
    manager = make_manager()
    manager._publisher = FakeStreamPublisher()  # stale
    manager._active_cameras.add("front")
    manager._current_url = "wss://old"
    manager._current_jwt = _jwt("old-jti")
    manager._current_room = "room"
    manager._jwt_renewal = FakeRenewal()
    manager._current_camera_id = "all"
    manager._recovery_generation = 1

    def fake_request_credentials(camera_id):
        # 模拟服务端 RTC_TOKEN_RENEW 返回轮换后的 url+token
        manager.on_token_renewed(
            make_cmd(token=_jwt("new-jti"), url="wss://rotated")
        )
        return True

    manager._request_latest_credentials = fake_request_credentials

    asyncio.run(manager._do_recover_streaming(1))

    urls = [
        p.connect_calls[0][0]
        for p in FakeStreamPublisher.instances
        if p.connect_calls
    ]
    assert urls == ["wss://old", "wss://rotated"]
    assert manager._publisher.connected is True
    assert manager._publisher.published == ["front"]
    # 恢复成功后按最新 token 重新启动 JWT 续签
    assert manager._jwt_renewal is not None
    assert manager._jwt_renewal.started["jwt"] == _jwt("new-jti")


def test_recovery_cancelled_generation_does_not_connect():
    manager = make_manager()
    manager._publisher = FakeStreamPublisher()
    manager._active_cameras.add("front")
    manager._recovery_generation = 2
    manager._recovery_cancel.set()

    asyncio.run(manager._do_recover_streaming(1))

    assert [p for p in FakeStreamPublisher.instances if p.connect_calls] == []
    assert manager._recovering is False


def test_initial_start_retries_with_renewed_sfu_url():
    manager = make_manager(
        start_connect_attempts=2,
        start_total_timeout_s=1.0,
        start_retry_backoff_s=0.01,
    )
    manager._control_generation = 1
    manager._desired_state = "running"
    manager._current_url = "wss://old"
    manager._current_jwt = _jwt("old-jti")
    manager._current_room = "room"

    def fake_request_credentials(camera_id):
        manager.on_token_renewed(
            make_cmd(token=_jwt("new-jti"), url="wss://rotated")
        )
        return True

    manager._request_latest_credentials = fake_request_credentials

    asyncio.run(
        manager._do_start_streaming(
            make_cmd(url="wss://old"),
            ["front"],
            generation=1,
            rebuild=True,
        )
    )

    urls = [
        publisher.connect_calls[0][0]
        for publisher in FakeStreamPublisher.instances
        if publisher.connect_calls
    ]
    assert urls == ["wss://old", "wss://rotated"]
    assert manager._publisher.connected is True
    assert manager._publisher.published == ["front"]
    assert manager._active_cameras == {"front"}
