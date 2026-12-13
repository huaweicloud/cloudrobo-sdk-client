"""Regression tests for CameraManager lifecycle across wss failures.

Bug: after a permanent wss disconnect the ``StreamPublisher`` is dead
(``connected == False``) but ``_active_cameras`` still holds the camera ids.
``start_streaming()`` used to short-circuit every subsequent CAMERA_START
with ALREADY_ACTIVE based on that stale in-memory set, so the server could
never bring the stream back.

The fix verifies publisher liveness before treating a camera as active and,
when rebuilding, stops the stale capture loops (they are bound to
VideoSources owned by the old publisher).
"""

from __future__ import annotations

import asyncio

from cloudrobo_r2c.camera import camera_manager as camera_manager_module
from cloudrobo_r2c.camera.camera_manager import CameraManager
from cloudrobo_r2c.camera.enums import ErrorCode
from cloudrobo_r2c.common.models import CameraCommand


class FakePublisher:
    def __init__(self, connected: bool = True):
        self.connected = connected
        self.disconnected = False
        self.published = []
        self.sources = {}
        self.current_url = "wss://livekit.example"

    async def connect(self, url, token, room):
        self.connected = True

    async def disconnect(self):
        self.disconnected = True
        self.connected = False

    async def create_and_publish_track(self, camera_id, width=0, height=0):
        self.published.append(camera_id)
        self.sources[camera_id] = object()

    def video_source(self, camera_id):
        return self.sources[camera_id]


class FakeCapture:
    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


class FakeRenewal:
    def __init__(self, *args, **kwargs):
        self.started = None
        self.stopped = False

    def start(self, **kwargs):
        self.started = kwargs

    def stop(self):
        self.stopped = True


class FakeFrameSource:
    """Frame slot source: no frames yet (enumeration falls back to defaults)."""

    def get_latest_frame(self, key):
        return None

    def get_latest_timestamp(self, key):
        return 0.0


def make_manager():
    manager = CameraManager(
        session=None,
        frame_source=FakeFrameSource(),
        camera_streaming_cfg={"camera_device_map": {"front": "/dev/video0"}},
    )
    events = []
    manager._report_event = lambda *args, **kwargs: events.append((args, kwargs))
    manager._ensure_loop = lambda: None
    return manager, events


def make_cmd(camera_id: str = "front") -> CameraCommand:
    return CameraCommand.from_dict(
        {
            "command": "CAMERA_START",
            "camera_id": camera_id,
            "token": "jwt",
            "url": "wss://livekit.example",
            "room": "room",
            "expires_in": 3600,
            "renewal_before": 600,
        }
    )


def _capture_submissions(monkeypatch):
    """Replace coroutine submission with a recorder; close the coroutine."""
    submitted = []

    def fake_submit(coro, loop):
        submitted.append(coro)
        coro.close()
        return None

    monkeypatch.setattr(
        camera_manager_module.asyncio, "run_coroutine_threadsafe", fake_submit
    )
    return submitted


def test_start_is_idempotent_when_publisher_is_connected(monkeypatch):
    manager, events = make_manager()
    manager._publisher = FakePublisher(connected=True)
    manager._active_cameras.add("front")
    submitted = _capture_submissions(monkeypatch)

    manager.start_streaming(make_cmd())

    assert len(events) == 1
    assert events[0][1]["error_code"] == ErrorCode.ALREADY_ACTIVE
    assert submitted == []
    assert manager._active_cameras == {"front"}


def test_start_rebuilds_after_wss_disconnect(monkeypatch):
    manager, events = make_manager()
    manager._publisher = FakePublisher(connected=False)
    manager._active_cameras.add("front")
    submitted = _capture_submissions(monkeypatch)

    manager.start_streaming(make_cmd())

    # 不能再用 ALREADY_ACTIVE 短路；应重新进入启动流程
    assert events == []
    assert len(submitted) == 1
    assert manager._active_cameras == set()
    assert manager._pending_cameras == {"front"}


def test_start_all_rebuilds_after_wss_disconnect(monkeypatch):
    manager, events = make_manager()
    manager._publisher = FakePublisher(connected=False)
    manager._active_cameras.add("front")
    submitted = _capture_submissions(monkeypatch)

    manager.start_streaming(make_cmd("all"))

    assert events == []
    assert len(submitted) == 1
    assert manager._active_cameras == set()
    assert manager._pending_cameras == {"front"}


def test_do_start_replaces_stale_publisher_and_captures(monkeypatch):
    manager, events = make_manager()
    stale_publisher = FakePublisher(connected=False)
    stale_capture = FakeCapture()
    stale_renewal = FakeRenewal()
    manager._publisher = stale_publisher
    manager._captures = {"front": stale_capture}
    manager._active_cameras.add("front")
    manager._pending_cameras.add("front")
    manager._jwt_renewal = stale_renewal

    created_publishers = []

    class RecordingPublisher(FakePublisher):
        def __init__(self, *args, **kwargs):
            super().__init__(connected=False)
            created_publishers.append(self)

    monkeypatch.setattr(
        camera_manager_module, "StreamPublisher", RecordingPublisher
    )
    new_renewals = []

    class RecordingRenewal(FakeRenewal):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            new_renewals.append(self)

    monkeypatch.setattr(
        camera_manager_module, "JwtRenewalManager", RecordingRenewal
    )
    started_captures = []
    monkeypatch.setattr(
        manager,
        "_start_camera_capture",
        lambda camera_id: started_captures.append(camera_id),
    )

    asyncio.run(manager._do_start_streaming(make_cmd(), ["front"]))

    # 旧 publisher / 取帧器 / JWT 续签定时器全部释放
    assert stale_publisher.disconnected is True
    assert stale_capture.stopped is True
    assert stale_renewal.stopped is True
    assert manager._captures == {}

    # 新 publisher 重新建连并发布 front 轨道，状态收敛为 active
    assert len(created_publishers) == 1
    assert manager._publisher is created_publishers[0]
    assert manager._publisher.published == ["front"]
    assert started_captures == ["front"]
    assert manager._active_cameras == {"front"}
    assert manager._pending_cameras == set()

    # 新 JWT 续签定时器按本次 CAMERA_START 的 token 重新启动
    assert len(new_renewals) == 1
    assert new_renewals[0].started["jwt"] == "jwt"


def test_scheduling_failure_clears_pending(monkeypatch):
    manager, events = make_manager()

    def fail_submit(coro, loop):
        coro.close()
        raise RuntimeError("event loop closed")

    monkeypatch.setattr(
        camera_manager_module.asyncio, "run_coroutine_threadsafe", fail_submit
    )

    manager.start_streaming(make_cmd())

    # 调度失败不能残留 pending，否则后续 CAMERA_START 永久 ALREADY_ACTIVE
    assert manager._pending_cameras == set()
    assert len(events) == 1
    assert events[0][1]["error_code"] == ErrorCode.CAMERA_START_FAILED


def test_stale_stop_does_not_kill_newer_start(monkeypatch):
    manager, _ = make_manager()
    publisher = FakePublisher(connected=True)
    manager._publisher = publisher
    manager._active_cameras.add("front")
    submitted = []

    def record(coro, loop):
        submitted.append(coro)
        return None

    monkeypatch.setattr(
        camera_manager_module.asyncio, "run_coroutine_threadsafe", record
    )

    manager.stop_streaming(
        CameraCommand.from_dict({"command": "CAMERA_STOP", "camera_id": "all"})
    )
    assert len(submitted) == 1
    stop_coro = submitted.pop()

    manager.start_streaming(make_cmd())
    # 最新 START 已使排队的 STOP 过期，无需再创建启动协程。
    assert submitted == []

    asyncio.run(stop_coro)

    assert publisher.disconnected is False
    assert manager._active_cameras == {"front"}
    assert manager._desired_state == "running"


def test_new_start_supersedes_pending_old_sfu(monkeypatch):
    manager, events = make_manager()
    submitted = _capture_submissions(monkeypatch)

    manager.start_streaming(make_cmd())
    first_generation = manager._control_generation
    assert manager._pending_cameras == {"front"}
    assert len(submitted) == 1

    rotated = make_cmd()
    rotated.url = "wss://sfu-b.example"
    rotated.token = "jwt-b"
    rotated.command_id = "start-b"
    manager.start_streaming(rotated)

    assert manager._control_generation > first_generation
    assert manager._pending_cameras == {"front"}
    assert manager._pending_generations["front"] == manager._control_generation
    assert manager._desired_identity[1] == "wss://sfu-b.example"
    assert len(submitted) == 2
    assert not any(
        kwargs.get("error_code") == ErrorCode.ALREADY_ACTIVE
        for _, kwargs in events
    )


def test_start_all_schedules_missing_camera(monkeypatch):
    manager = CameraManager(
        session=None,
        frame_source=FakeFrameSource(),
        camera_streaming_cfg={
            "camera_device_map": {
                "front": "/dev/video0",
                "wrist": "/dev/video1",
            }
        },
    )
    manager._report_event = lambda *args, **kwargs: None
    manager._ensure_loop = lambda: None
    manager._publisher = FakePublisher(connected=True)
    manager._active_cameras.add("front")
    submitted = _capture_submissions(monkeypatch)

    manager.start_streaming(make_cmd("all"))

    assert len(submitted) == 1
    # 已健康的 front 不重复启动，只补齐 wrist。
    assert manager._pending_cameras == {"wrist"}
    assert manager._pending_generations["wrist"] == manager._control_generation


def test_camera_start_result_carries_command_id(monkeypatch):
    manager, events = make_manager()
    manager._publisher = FakePublisher(connected=True)
    manager._active_cameras.add("front")
    _capture_submissions(monkeypatch)
    command = make_cmd()
    command.command_id = "cmd-start-1"

    manager.start_streaming(command)

    assert events[0][1]["command_id"] == "cmd-start-1"


def test_start_waits_for_first_frame_before_success(monkeypatch):
    manager, events = make_manager()
    manager._cfg["first_frame_timeout_s"] = 0.01
    manager._publisher = FakePublisher(connected=True)

    class NoFrameCapture:
        def wait_for_first_frame(self, timeout_s):
            return False

        def stop(self):
            pass

    monkeypatch.setattr(
        manager,
        "_start_camera_capture",
        lambda camera_id: NoFrameCapture(),
    )

    asyncio.run(
        manager._do_start_streaming(
            make_cmd(),
            ["front"],
            generation=manager._control_generation,
            rebuild=False,
        )
    )

    assert manager._active_cameras == set()
    assert len(events) == 1
    assert events[0][0][2] == "failed"
    assert "first frame" in events[0][1]["error_msg"]
