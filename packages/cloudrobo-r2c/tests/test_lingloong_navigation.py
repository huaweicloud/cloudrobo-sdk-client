"""Tests for the LingLoong SEER station-navigation integration."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

LINGLOONG_ROOT = Path(__file__).resolve().parents[1] / "examples" / "lingloong" / "robot"
if str(LINGLOONG_ROOT) not in sys.path:
    sys.path.insert(0, str(LINGLOONG_ROOT))

import seer_nav  # noqa: E402
from seer_nav import SeerError, SeerNavClient  # noqa: E402

MAP = "20261110094929257"
MAP_MD5 = "5275c80aca617f1e2ae4b809300ca84e"


class FakeSeerApi:
    def __init__(self) -> None:
        self.calls: List[tuple[int, Optional[dict]]] = []
        self.task_status = 0
        self.task_id = ""
        self.target_id = ""
        self.current_station = "LM4"
        self.locked = False
        self.owner = None
        self.x = 3.0666
        self.y = -1.4309
        self.angle = -0.0339
        self.is_stop = True
        self.vx = 0.0
        self.vy = 0.0
        self.w = 0.0
        self.task_payload: Dict[str, Any] = {}

    def request(self, code: int, payload: Optional[dict] = None) -> Dict[str, Any]:
        self.calls.append((code, payload))
        if code == 1000:
            return {
                "ret_code": 0,
                "vehicle_id": "AMB-01",
                "current_map": MAP,
                "current_map_md5": MAP_MD5,
            }
        if code == 1100:
            return {
                "ret_code": 0,
                "current_map": MAP,
                "current_map_md5": MAP_MD5,
                "task_status": self.task_status,
                "task_id": self.task_id,
                "target_id": self.target_id,
                "current_station": self.current_station,
                "x": self.x,
                "y": self.y,
                "angle": self.angle,
                "confidence": 0.9904,
                "is_stop": self.is_stop,
                "vx": self.vx,
                "vy": self.vy,
                "w": self.w,
                "emergency": False,
                "blocked": False,
                "errors": [],
                "fatals": [],
            }
        if code == 1060:
            return {"ret_code": 0, "locked": self.locked, "owner": self.owner}
        if code == 1301:
            return {
                "ret_code": 0,
                "stations": [
                    {"id": "LM1", "x": 0.009, "y": 0.012, "r": 3.1252},
                    {"id": "LM4", "x": 3.084, "y": -1.413, "r": -0.029},
                ],
            }
        if code == 3051:
            self.task_status = 1
            self.task_id = str(payload["task_id"])
            self.target_id = str(payload["id"])
            self.task_payload = dict(payload)
            return {"ret_code": 0}
        if code == 3066:
            self.task_status = 1
            last = payload["move_task_list"][-1]
            self.task_id = str(last["task_id"])
            self.target_id = str(last["id"])
            self.task_payload = dict(payload)
            return {"ret_code": 0}
        if code in (3001, 3002, 3003):
            if code == 3003:
                self.task_status = 6
            return {"ret_code": 0}
        raise AssertionError(f"unexpected SEER code {code}")


def make_client(execute: bool = True, **overrides: Any) -> SeerNavClient:
    cfg = {
        "host": "192.168.1.204",
        "execute": execute,
        "map_name": MAP,
        "map_md5": MAP_MD5,
        "poll_interval_s": 0.01,
        "timeout_s": 0.05,
        "stop_wait_s": 0.1,
    }
    cfg.update(overrides)
    client = SeerNavClient(cfg)
    client.api = FakeSeerApi()  # type: ignore[assignment]
    return client


def test_single_station_dispatch_and_arrival() -> None:
    client = make_client()
    client._dispatch_goal("goal-1", "LM1")
    api = client.api
    assert any(code == 3051 for code, _ in api.calls)
    payload = next(p for code, p in api.calls if code == 3051)
    assert payload == {
        "source_id": "SELF_POSITION",
        "id": "LM1",
        "task_id": payload["task_id"],
    }

    api.current_station = "LM1"
    api.x, api.y, api.angle = 0.009, 0.012, 3.1252
    api.task_status = 4
    client._poll_status()
    state = client.get_navigation_state()
    assert state["state"] == "completed"
    assert state["arrived"] is True
    assert state["goal_id"] == "goal-1"
    assert state["target"] == "LM1"
    assert state["map_name"] == MAP
    assert state["map_md5"] == MAP_MD5
    assert state["available_stations"] == ["LM1", "LM4"]


def test_success_waits_for_stop_then_completes() -> None:
    client = make_client()
    client._dispatch_goal("goal-wait", "LM1")
    api = client.api
    api.task_status = 4
    api.current_station = "LM1"
    api.x, api.y, api.angle = 0.009, 0.012, 3.1252
    api.is_stop = False
    api.vx = 0.1

    client._poll_status()
    state = client.get_navigation_state()
    assert state["state"] == "running"
    assert state["arrived"] is False
    assert "waiting for stable arrival" in state["error"]
    assert state["is_stop"] is False
    assert state["vx"] == 0.1
    assert client._active is not None

    api.is_stop = True
    api.vx = 0.0
    client._poll_status()
    state = client.get_navigation_state()
    assert state["state"] == "completed"
    assert state["arrived"] is True


def test_success_without_stop_fails_after_grace() -> None:
    client = make_client(arrival_grace_s=0.01)
    client._dispatch_goal("goal-slow", "LM1")
    api = client.api
    api.task_status = 4
    api.current_station = "LM1"
    api.x, api.y, api.angle = 0.009, 0.012, 3.1252
    api.is_stop = False
    api.vx = 0.1

    client._poll_status()
    assert client.get_navigation_state()["state"] == "running"
    time.sleep(0.03)
    client._poll_status()
    state = client.get_navigation_state()
    assert state["state"] == "failed"
    assert "did not pass within" in state["error"]
    assert client._active is None


def test_route_dispatch_builds_move_task_list() -> None:
    client = make_client()
    client._dispatch_route("goal-2", ["LM4", "LM1"])
    api = client.api
    payload = next(p for code, p in api.calls if code == 3066)
    assert payload["move_task_list"][0]["source_id"] == "LM4"
    assert payload["move_task_list"][0]["id"] == "LM1"
    assert len(payload["move_task_list"][0]["task_id"]) == 32


def test_preflight_rejects_map_md5_mismatch_and_lock() -> None:
    client = make_client(map_md5="wrong")
    with pytest.raises(SeerError):
        client._preflight()

    client = make_client()
    client.api.locked = True  # type: ignore[union-attr]
    with pytest.raises(SeerError):
        client._preflight()


def test_execute_false_rejects_dispatch() -> None:
    client = make_client(execute=False)
    with pytest.raises(PermissionError):
        client._dispatch_goal("goal-3", "LM1")
    assert all(code != 3051 for code, _ in client.api.calls)  # type: ignore[union-attr]


def test_teleop_cancel_waits_for_stop_and_claims_owner() -> None:
    client = make_client()
    client._dispatch_goal("goal-4", "LM1")
    ok, reason = client.cancel_and_wait_stopped()
    assert ok, reason
    assert client._owner == "teleop"
    assert client.get_navigation_state()["state"] == "canceled"


def test_adapter_forwards_nav_and_teleop_start() -> None:
    import lingloong_adapter as adapter

    robot = adapter.LingLoongHardwareAdapter(
        {"nav": {"enabled": True, "execute": False}}, ""
    )

    class FakeNav:
        def __init__(self) -> None:
            self.goals: List[tuple[str, str]] = []
            self.cancelled = 0
            self.released = 0

        def submit_goal(self, goal_id: str, station: str) -> None:
            self.goals.append((goal_id, station))

        def cancel_and_wait_stopped(self):
            self.cancelled += 1
            return True, "stopped"

        def release_teleop(self) -> None:
            self.released += 1

    fake = FakeNav()
    robot._nav = fake
    robot.send_action({"nav_goal": "LM1", "nav_goal_id": "goal-5"})
    assert fake.goals == [("goal-5", "LM1")]

    robot.send_action({"teleop_command": "start"})
    assert fake.cancelled == 1

    robot.send_action({"teleop_command": "finish"})
    assert fake.released == 1


def test_adapter_rejects_teleop_start_when_cancel_fails() -> None:
    import lingloong_adapter as adapter

    robot = adapter.LingLoongHardwareAdapter(
        {"nav": {"enabled": True, "execute": False}}, ""
    )

    class FakeNav:
        def cancel_and_wait_stopped(self):
            return False, "stop not confirmed"

    robot._nav = FakeNav()
    with pytest.raises(ValueError, match="teleop start rejected"):
        robot.send_action({"teleop_command": "start"})


def test_adapter_forwards_route_and_command() -> None:
    import lingloong_adapter as adapter

    robot = adapter.LingLoongHardwareAdapter(
        {"nav": {"enabled": True, "execute": False}}, ""
    )

    class FakeNav:
        def __init__(self) -> None:
            self.routes: List[tuple[str, List[str]]] = []
            self.commands: List[tuple[str, str]] = []

        def submit_route(self, goal_id: str, stations) -> None:
            self.routes.append((goal_id, list(stations)))

        def submit_command(self, goal_id: str, command: str) -> None:
            self.commands.append((goal_id, command))

    fake = FakeNav()
    robot._nav = fake
    robot.send_action({"nav_route": '["LM4","LM1"]', "nav_goal_id": "goal-8"})
    robot.send_action({"nav_command": "cancel", "nav_goal_id": "goal-8"})
    assert fake.routes == [("goal-8", ["LM4", "LM1"])]
    assert fake.commands == [("goal-8", "cancel")]


def test_seer_tcp_api_round_trip() -> None:
    import json
    import socket
    import threading

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.bind(("127.0.0.1", 19204))
    except OSError:
        server.close()
        pytest.skip("127.0.0.1:19204 unavailable")
    server.listen(1)

    def serve() -> None:
        conn, _ = server.accept()
        with conn:
            header = conn.recv(16)
            magic, version, seq, length, code, reserved = seer_nav.HEADER.unpack(header)
            body = conn.recv(length)
            reply = json.dumps({"ret_code": 0, "echo": body.decode()}).encode()
            conn.sendall(
                seer_nav.HEADER.pack(
                    0x5A, 1, seq, len(reply), code + 10000, bytes(6)
                )
                + reply
            )

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        api = seer_nav.SeerTcpApi("127.0.0.1", timeout_s=1.0)
        result = api.request(1100, {"return_laser": False})
        assert result["ret_code"] == 0
        thread.join(timeout=1.0)
    finally:
        server.close()


def test_snapshot_converts_to_navigation_state() -> None:
    from navigation_state import NavigationState

    client = make_client()
    client._dispatch_goal("goal-7", "LM1")
    client._poll_status()
    state = NavigationState.from_dict(client.get_navigation_state())
    assert state.goal_id == "goal-7"
    assert state.target == "LM1"
    assert state.state == "running"


def test_navigation_state_collector_accepts_tick() -> None:
    import lingloong_adapter as adapter

    robot = adapter.LingLoongHardwareAdapter(
        {"nav": {"enabled": True, "execute": False}}, ""
    )

    class FakeNav:
        def get_navigation_state(self):
            return {"timestamp": 1, "source": "seer", "state": "running"}

    robot._nav = FakeNav()
    assert robot.get_navigation_state(0)["state"] == "running"


def test_navigation_state_round_trip() -> None:
    from navigation_state import NavigationState

    payload = {
        "timestamp": 1765000000000,
        "source": "seer",
        "goal_id": "goal-6",
        "task_id": "task-6",
        "state": "running",
        "target": "LM1",
        "route": ["LM4", "LM1"],
        "task_status": 1,
        "current_station": "LM4",
        "arrived": False,
        "position_error_m": 3.4,
        "yaw_error_rad": 0.2,
        "error": "",
        "current_pose": [3.0, -1.4, 0.0, 0.0, 0.0, 0.0, 1.0],
        "target_pose": [0.009, 0.012, 0.0, 0.0, 0.0, 1.0, 0.0],
        "confidence": 0.99,
        "map_name": MAP,
        "map_md5": MAP_MD5,
        "available_stations": ["LM1", "LM4"],
        "is_stop": True,
        "vx": 0.001,
        "vy": 0.002,
        "w": 0.003,
    }
    state = NavigationState.from_dict(payload)
    back = NavigationState.from_protobuf(state.serialize())
    assert back.goal_id == "goal-6"
    assert back.target == "LM1"
    assert back.route == ["LM4", "LM1"]
    assert back.current_pose == payload["current_pose"]
    assert back.available_stations == ["LM1", "LM4"]
    assert back.is_stop is True
    assert back.to_dict()["vx"] == 0.001
    assert back.to_dict()["timestamp"] == 1765000000000
