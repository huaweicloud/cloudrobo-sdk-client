"""Local process boundary for the UDP driver and a deterministic simulator."""

from __future__ import annotations

import json
import select
import subprocess
import sys
import time
from typing import Any

JOINT_NAMES = [
    f"{leg}_{joint}" for leg in ("fl", "fr", "rl", "rr") for joint in ("abad", "hip", "knee")
]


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
            sys.executable,
            "-m",
            "cloudrobo_r2c.robots.genisom.l1.udp_backend",
            "--host",
            host,
            "--send-port",
            str(send_port),
            "--recv-port",
            str(recv_port),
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
        self.process = subprocess.Popen(
            self.argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            start_new_session=True,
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
