"""Use the OEM L1 keys through a local R2C session in an Ubuntu terminal."""

from __future__ import annotations

import argparse
import math
import os
import select
import signal
import sys
import termios
import time
import tty
from contextlib import contextmanager

from cloudrobo_r2c.common.models import ExtensionValue

from . import loopback_r2c as r2c

DIRECTIONS = {
    "w": "forward",
    "s": "backward",
    "a": "left",
    "d": "right",
    "q": "turn-left",
    "e": "turn-right",
}
POSTURE_COMMANDS = {"1": "sit_down", "2": "stand_up"}
POSTURE_MODES = r2c.MOTION_MODES | {r2c.SEATED_MODE}
INIT_MODE = 7
START_MODES = {
    "1": POSTURE_MODES,
    "2": POSTURE_MODES | {INIT_MODE},
    "y": {r2c.SEATED_MODE},
}
COMMAND_KEYS = POSTURE_COMMANDS.keys() | {"0", "y"}
REPEAT_GAP_S = 0.75
CONFIRM_ESTOP_S = 10.0


class StopPressed(Exception):
    """Interrupt the current action and send a preemptive stop."""


class TerminalKeys:
    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.last_seen: dict[str, float] = {}

    def read(self) -> str:
        if not select.select([self.fd], [], [], 0)[0]:
            return ""
        data = os.read(self.fd, 4096)
        if not data:
            raise KeyboardInterrupt
        keys = data.decode("ascii", errors="replace")
        if "c" in keys:
            return "c"
        if all(key in DIRECTIONS for key in keys):
            return keys
        now = time.monotonic()
        latest = self.last_seen.get(keys, -math.inf)
        for key in keys:
            if key in COMMAND_KEYS:
                self.last_seen[key] = now
        if len(data) == 1 and keys in COMMAND_KEYS and now - latest >= REPEAT_GAP_S:
            return keys
        return ""


@contextmanager
def terminal_keys():
    fd = sys.stdin.fileno()
    original = termios.tcgetattr(fd)
    tty.setcbreak(fd, termios.TCSAFLUSH)
    try:
        yield TerminalKeys(fd)
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, original)


class KeyboardSession:
    def __init__(
        self, session, inbox, deadline: float, keys: TerminalKeys, *, native: bool
    ) -> None:
        self.session = session
        self.inbox = inbox
        self.deadline = deadline
        self.keys = keys
        self.native = native
        self.backend = "native" if native else "sim"
        self.estop_enabled = not native or os.environ.get(r2c.ESTOP_ENV) == "1"
        self.observation = None
        self.status = {}
        self.drive_control_active = False

    def sample(self, deadline: float, *, starting: bool = False) -> None:
        after_id = self.observation.id if self.observation is not None else 0
        self.observation = r2c.next_observation(self.inbox, deadline, after_id)
        r2c.require_fresh_observation(self.observation, max_age_ms=750)
        self.status = r2c.read_status(self.observation, self.backend)
        if self.status.get("connected") is not True:
            if starting:
                return
            raise RuntimeError("L1 feedback disconnected")
        r2c.check_joint_positions(self.observation)
        if self.native and (
            not self.status.get("allow_motion") or not self.status.get("allow_full_input")
        ):
            raise RuntimeError("Native keyboard motion permissions could not be confirmed")

    def during_action(self, deadline: float, *, cancelable: bool = True) -> str:
        self.sample(min(deadline, time.monotonic() + 0.6))
        keys = self.keys.read()
        if keys == "c" and cancelable:
            raise StopPressed
        return keys

    def at_rest(self) -> bool:
        return self.status.get("motion_active", False) is False and r2c.stationary(self.status)

    def sdk_armed(self) -> bool:
        return (
            self.status["armed"]
            and self.status.get("function_mode") == r2c.SDK_FUNCTION_MODE
            and (not self.native or self.status.get("arm_requested") is True)
        )

    def disarmed(self) -> bool:
        return not self.status["armed"] and (
            not self.native or self.status.get("arm_requested") is False
        )

    def send(self, name: str) -> None:
        r2c.publish_paired(
            self.session, self.observation, r2c.PRIMITIVE_FIELD, ExtensionValue.from_string(name)
        )

    def stop(self) -> None:
        r2c.publish_action(
            self.session, -1, r2c.PRIMITIVE_FIELD, ExtensionValue.from_string("stop")
        )
        self.drive_control_active = False
        print("STOP_PUBLISHED", flush=True)

    def confirm_stop(self) -> None:
        deadline = min(self.deadline, time.monotonic() + 3.0)
        while True:
            self.during_action(deadline, cancelable=False)
            if self.disarmed() and self.at_rest():
                print(
                    f"DISARM_CONFIRMED mode={self.status['control_mode']} armed=false", flush=True
                )
                return

    def arm(self, modes: set[int]) -> list[tuple[str, int]]:
        self.send("arm")
        deadline = min(self.deadline, time.monotonic() + 4.0)
        direction_presses: list[tuple[str, int]] = []
        while True:
            keys = self.during_action(deadline)
            if keys and all(key in DIRECTIONS for key in keys):
                direction_presses.append((keys, time.monotonic_ns()))
            if self.status["control_mode"] not in modes or not self.at_rest():
                raise RuntimeError("L1 mode or motion changed while acquiring SDK control")
            if self.sdk_armed():
                print(f"SDK_CONTROL_CONFIRMED function={r2c.SDK_FUNCTION_MODE}", flush=True)
                return direction_presses

    def drive(self, direction_presses: list[tuple[str, int]]) -> None:
        axis_inputs: dict[int, tuple[float, int]] = {}
        previous_axes = r2c.ZERO
        session_end_ns = int(self.deadline * 1_000_000_000)
        while True:
            now_ns = time.monotonic_ns()
            for keys, key_read_ns in direction_presses:
                expiry_ns = min(
                    key_read_ns + int(r2c.HOLD_DURATION_S * 1_000_000_000), session_end_ns
                )
                for key in keys:
                    for axis, value in enumerate(r2c.hold_axes(DIRECTIONS[key])):
                        if value:
                            axis_inputs[axis] = (value, expiry_ns)
            axis_inputs = {axis: entry for axis, entry in axis_inputs.items() if entry[1] > now_ns}
            if not axis_inputs:
                # The bridge also zeros the OEM axes once the last lease expires.
                cutoff_ns = min(now_ns + int(r2c.HOLD_LEASE_S * 1_000_000_000), session_end_ns)
                if r2c.publish_hold_lease(self.session, self.observation, r2c.ZERO, cutoff_ns):
                    print("MOVE_NEUTRAL_REQUESTED", flush=True)
                return

            axes = tuple(axis_inputs.get(axis, (0.0, 0))[0] for axis in range(3))
            cutoff_ns = min(entry[1] for entry in axis_inputs.values())
            published = r2c.publish_hold_lease(self.session, self.observation, axes, cutoff_ns)
            if published and axes != previous_axes:
                if direction_presses:
                    elapsed_ms = (time.monotonic_ns() - direction_presses[-1][1]) / 1_000_000
                    print(f"MOVE axes={axes} read_to_publish_ms={elapsed_ms:.1f}", flush=True)
                else:
                    print(f"MOVE axes={axes} reason=axis_expired", flush=True)
                previous_axes = axes
            keys = self.during_action(min(self.deadline, time.monotonic() + r2c.HOLD_LEASE_S))
            direction_presses = (
                [(keys, time.monotonic_ns())]
                if keys and all(key in DIRECTIONS for key in keys)
                else []
            )
            if not self.sdk_armed() or self.status["control_mode"] not in r2c.MOTION_MODES:
                raise RuntimeError("Lost SDK control or standing feedback during movement")

    def run_directions(self, keys: str) -> None:
        key_read_ns = time.monotonic_ns()
        if self.status["control_mode"] not in r2c.MOTION_MODES or (
            not self.sdk_armed() and (not self.at_rest() or not self.disarmed())
        ):
            print(
                f"KEY_REJECTED keys={keys} mode={self.status['control_mode']}；请先确认站稳",
                flush=True,
            )
            return

        self.drive_control_active = True
        try:
            direction_presses = [(keys, key_read_ns)]
            if not self.sdk_armed():
                direction_presses.extend(self.arm(r2c.MOTION_MODES))
            self.drive(direction_presses)
        except StopPressed:
            print("KEY_ACTION_CANCELLED", flush=True)
            self.stop()
            self.confirm_stop()

    def wait_at_rest(self, modes: set[int], *, armed: bool) -> None:
        deadline = min(self.deadline, time.monotonic() + 12.0)
        count = 0
        previous_timestamp = self.observation.timestamp
        while count < r2c.STABLE_SEATED_SAMPLES:
            self.during_action(deadline)
            if not (self.sdk_armed() if armed else self.disarmed()):
                raise RuntimeError("Unexpected SDK control state while checking posture")
            timestamp = self.observation.timestamp
            if (
                self.status["control_mode"] in modes
                and self.at_rest()
                and timestamp > previous_timestamp
            ):
                count += 1
            else:
                count = 0
            previous_timestamp = timestamp

    def run_key(self, key: str) -> bool:
        modes = START_MODES[key]
        mode = self.status["control_mode"]
        if self.drive_control_active and self.at_rest():
            self.stop()
            self.confirm_stop()
            mode = self.status["control_mode"]
        if mode not in modes or not self.at_rest() or not self.disarmed():
            print(f"KEY_REJECTED key={key} mode={mode}; 核对姿态、停稳和原厂控制状态", flush=True)
            return True

        estop_sent = False
        try:
            if key == "y":
                self.wait_at_rest(modes, armed=False)
            self.arm(modes)
            if key in POSTURE_COMMANDS:
                command = POSTURE_COMMANDS[key]
                self.send(command)
                print(f"POSTURE_PUBLISHED action={command}", flush=True)
                self.wait_at_rest({r2c.SEATED_MODE} if key == "1" else r2c.MOTION_MODES, armed=True)
                print(
                    f"POSTURE_FEEDBACK action={command} mode={self.status['control_mode']}；请现场确认姿态",
                    flush=True,
                )
            else:
                estop_sent = True
                self.send("emergency_stop")
                print("OEM_ESTOP_PUBLISHED", flush=True)
                deadline = min(self.deadline, time.monotonic() + 4.0)
                while True:
                    self.during_action(deadline, cancelable=False)
                    if self.status["control_mode"] == r2c.ESTOP_MODE and self.disarmed():
                        print(
                            "OEM_ESTOP_CONFIRMED mode=4 armed=false；请现场确认完全趴地", flush=True
                        )
                        return False
        except StopPressed:
            print("KEY_ACTION_CANCELLED", flush=True)
        finally:
            if not estop_sent:
                self.stop()
        self.confirm_stop()
        return True

    def run(self) -> None:
        startup_deadline = min(self.deadline, time.monotonic() + 5.0)
        while self.status.get("connected") is not True:
            self.sample(startup_deadline, starting=True)
        print(
            f"KEYBOARD_READY backend={self.backend} mode={self.status['control_mode']}", flush=True
        )
        print(
            "w/s 前进/后退，a/d 左/右平移，q/e 左/右旋转，c 停移，1 匍匐低姿，2 站立，Ctrl+C 退出",
            flush=True,
        )
        print("快速连按不同轴可叠加，例如 w 后接 q；按 c 立即请求归零。", flush=True)
        print(
            "0 完全趴地并失能，按提示确认" if self.estop_enabled else "0 失能键未启用", flush=True
        )
        mode = self.status["control_mode"]
        if mode == INIT_MODE:
            print("INIT(7)：请确认周围清空，再按 2 申请 SDK 控制权并站立。", flush=True)
        elif mode == r2c.ESTOP_MODE:
            print(
                "EMERGENCY_STOP(4)：请先在现场按设备流程复位，回到 INIT(7) 后按 2 站立。",
                flush=True,
            )
        elif mode not in POSTURE_MODES:
            print(f"当前控制模式 {mode}，请核对急停及现场状态。", flush=True)

        confirm_until = 0.0
        try:
            while time.monotonic() < self.deadline:
                self.sample(min(self.deadline, time.monotonic() + 1.0))
                keys = self.keys.read()
                if not keys:
                    continue
                if keys == "0":
                    confirm_until = 0.0
                    if (
                        self.estop_enabled
                        and self.status["control_mode"] == r2c.SEATED_MODE
                        and self.at_rest()
                        and self.disarmed()
                    ):
                        confirm_until = time.monotonic() + CONFIRM_ESTOP_S
                        print(
                            "ESTOP_CONFIRM：确认机身已有支撑、下方无人或物品，10 秒内按 y 失能；c 取消。",
                            flush=True,
                        )
                    else:
                        print("KEY_REJECTED key=0；需要允许失能且处于静止匍匐低姿", flush=True)
                elif keys == "y" and time.monotonic() >= confirm_until:
                    continue
                else:
                    confirm_until = 0.0
                    if keys == "c":
                        self.stop()
                        self.confirm_stop()
                    elif all(key in DIRECTIONS for key in keys):
                        self.run_directions(keys)
                    elif not self.run_key(keys):
                        return
        finally:
            if self.drive_control_active:
                self.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--native",
        action="store_true",
        help="Use the real L1 over Wi-Fi; defaults to the simulator",
    )
    parser.add_argument(
        "--timeout-s", type=float, default=600.0, help="Session time limit in seconds"
    )
    args = parser.parse_args()
    if not math.isfinite(args.timeout_s) or args.timeout_s <= 0:
        parser.error("--timeout-s must be a positive finite number")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.error("Run in an interactive terminal")

    signal.signal(signal.SIGHUP, r2c.handle_edge_termination)
    signal.signal(signal.SIGTERM, r2c.handle_edge_termination)

    def keyboard(session, inbox, deadline):
        with terminal_keys() as keys:
            KeyboardSession(session, inbox, deadline, keys, native=args.native).run()

    profile = r2c.KEYBOARD_NATIVE_PROFILE if args.native else r2c.KEYBOARD_SIM_PROFILE
    try:
        with r2c.edge_profile(profile) as path:
            r2c.run_loopback(args.timeout_s, profile, path, keyboard=keyboard)
    except KeyboardInterrupt:
        print("KEYBOARD_EXIT：已请求关闭本机会话", flush=True)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"R2C keyboard stopped: {error}\n")


if __name__ == "__main__":
    main()
