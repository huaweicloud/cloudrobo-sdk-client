"""Local process boundary for the UDP driver and a deterministic simulator."""

from __future__ import annotations

import json
import os
import re
import select
import socket
import subprocess
import sys
import time
from typing import Any

JOINT_NAMES = [
    f"{leg}_{joint}" for leg in ("fl", "fr", "rl", "rr") for joint in ("abad", "hip", "knee")
]

# 传给本机辅助进程的主机名/IP 只允许这些字符；不能以 '-' 开头，避免配置值被
# 当成额外命令行选项（参数注入）。长度上限取主机名规范值。
_HOST_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._:-]{0,251}[A-Za-z0-9])?")


def _checked_host(host: Any) -> str:
    """Validate the helper host argument before it becomes a child-process argv item."""
    value = str(host).strip()
    if not _HOST_PATTERN.fullmatch(value):
        raise ValueError(f"Invalid native helper host: {host!r}")
    return value


def _checked_port(port: Any, field: str) -> str:
    """Validate a TCP/UDP port before it becomes a child-process argv item."""
    value = int(port)
    if not 1 <= value <= 65535:
        raise ValueError(f"Invalid native helper {field}: {port!r}")
    return str(value)


def _local_address_for_host(host: str, port: int) -> str:
    """Return the local interface address that routes to *host* (loopback fallback)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((host, port))
            return probe.getsockname()[0] or "127.0.0.1"
    except OSError:
        return "127.0.0.1"


class NativeBackend:
    def __init__(
        self,
        host: str,
        send_port: int,
        recv_port: int,
        allow_motion: bool,
        allow_special: bool,
        allow_full_input: bool,
    ) -> None:
        self.argv = [
            os.path.realpath(sys.executable),
            "-m",
            "cloudrobo_r2c.robots.genisom.l1.udp_backend",
            "--host",
            _checked_host(host),
            "--bind",
            _local_address_for_host(_checked_host(host), int(send_port)),
            "--send-port",
            _checked_port(send_port, "send_port"),
            "--recv-port",
            _checked_port(recv_port, "recv_port"),
        ]
        if allow_motion:
            self.argv.append("--allow-motion")
        if allow_special:
            self.argv.append("--allow-special")
        if allow_full_input:
            self.argv.append("--allow-full-input")
        self.process: subprocess.Popen[bytes] | None = None
        self.request_id = 0

    def start(self) -> None:
        # 参数以列表形式传给子进程，不经 shell 解析；显式关闭 shell 复用多余 fd，
        # 解释器路径已在 argv[0] 取 realpath，argv 其余元素均经校验/内部生成，
        # 因此不存在命令注入面（安全扫描要求显式声明这些约束）。
        self.process = subprocess.Popen(
            self.argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            start_new_session=True,
            shell=False,
            close_fds=True,
        )

    def request(self, op: str, **fields: Any) -> dict[str, Any]:
        process = self.process
        if process is None or process.poll() is not None:
            raise RuntimeError("Native L1 helper is not running")
        if process.stdin is None or process.stdout is None:
            raise RuntimeError("Native L1 helper pipes are not available")
        self.request_id += 1
        command = {"id": self.request_id, "op": op, **fields}
        try:
            process.stdin.write(json.dumps(command, allow_nan=False).encode() + b"\n")
            process.stdin.flush()
            if not select.select([process.stdout], [], [], 2.0)[0]:
                raise TimeoutError("Timed out waiting for the native L1 helper")
            response = json.loads(process.stdout.readline())
            if response.get("id") != self.request_id:
                raise RuntimeError("Native L1 helper replied with the wrong request ID")
        except (OSError, RuntimeError, ValueError):
            self.close()
            raise
        if response.get("ok") is not True:
            raise RuntimeError(f"Native L1 helper rejected {op}: {response.get('error')}")
        return response["result"]

    def close(self) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        if process.stdin is None or process.stdout is None:
            raise RuntimeError("Native L1 helper pipes are not available")
        try:
            process.stdin.close()  # EOF lets the helper neutralize motion before exiting.
        except BrokenPipeError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        finally:
            process.stdout.close()


class SimBackend:
    """Synthetic feedback for local protocol checks, with no I/O."""

    def __init__(self) -> None:
        self.armed = False
        self.function_mode = 1
        self.control_mode = 1
        self.velocity = [0.0, 0.0, 0.0]
        self.deadline = 0.0

    def start(self) -> None:
        self.close()

    def close(self) -> None:
        self.armed = False
        self.velocity = [0.0, 0.0, 0.0]
        self.deadline = 0.0

    def request(self, op: str, **fields: Any) -> dict[str, Any]:
        if op == "arm":
            self.armed = True
            self.function_mode = 3
        elif op == "drive":
            self.velocity = [fields["forward"], fields["lateral"], fields["yaw"]]
            self.deadline = time.monotonic() + fields["duration_s"]
        elif op == "remote_input":
            forward, yaw, lateral, _ = fields["axes"]
            self.velocity = [forward, lateral, yaw]
            self.deadline = time.monotonic() + fields["duration_s"]
            if "deadline_monotonic_ns" in fields:
                self.deadline = min(self.deadline, fields["deadline_monotonic_ns"] / 1_000_000_000)
        elif op == "oem_command":
            self.velocity = [0.0, 0.0, 0.0]
            name = fields["name"]
            self.control_mode = {
                "stand_up": 1,
                "sit_down": 2,
                "lock_mode": 3,
                "emergency_stop": 4,
                "move_mode": 5,
                "balance_stand_mode": 6,
            }.get(name, self.control_mode)
            self.function_mode = {
                "remote_control_right": 1,
                "general_sdk_control_right": 4,
                "roamerx_control_right": 5,
            }.get(name, self.function_mode)
            if self.function_mode != 3 or name == "emergency_stop":
                self.armed = False
        elif op == "stop":
            self.close()
        elif op == "status":
            if time.monotonic() >= self.deadline:
                self.velocity = [0.0, 0.0, 0.0]
            return {
                "connected": True,
                "is_sdk_mode": self.armed,
                "battery": {"percentage": 100},
                "mode": self.control_mode,
                "control_mode": self.control_mode,
                "function_mode": self.function_mode,
                "body_velocity": self.velocity.copy(),
                "joint_names": JOINT_NAMES,
                "joint_position": [0.0] * 12,
                "joint_velocity": [0.0] * 12,
                "joint_torque": [0.0] * 12,
            }
        return {"command_issued": True}
