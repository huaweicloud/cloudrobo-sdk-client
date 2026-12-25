"""Local telemetry and single-pulse jog through the registered R2C adapter."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any, Callable

import yaml

from cloudrobo_r2c.robots.robot_factory import RobotFactory

from . import CONFIG_DIR
from .adapter import (
    OEM_COMMANDS,
    RESTRICTED_COMMANDS,
    GenisomL1Adapter,
    validate_remote_input,
    validate_twist,
)

CONTROL_MODES = {
    0: "NULL",
    1: "STAND_UP",
    2: "SIT_DOWN",
    3: "LOCK_MODE",
    4: "EMERGENCY_STOP",
    5: "MOVE_MODE",
    6: "BALANCE_STAND",
    7: "INIT",
}


def wait_for_state(
    adapter: GenisomL1Adapter, predicate: Callable[[dict[str, Any]], bool], error: str
) -> dict[str, Any]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = adapter.get_observation()
        if predicate(state):
            return state
        time.sleep(0.08)
    raise TimeoutError(error)


def print_state(state: dict[str, Any], summary: bool) -> None:
    if summary:
        mode = state.get("control_mode", state.get("mode"))
        velocity = state.get("body_velocity") or []
        print(
            f"L1_STATUS backend={state['backend']} connected={state['connected']} "
            f"mode={CONTROL_MODES.get(mode, 'UNKNOWN')}({mode}) "
            f"function={state.get('function_mode')} armed={state['armed']} "
            f"joints={len(state.get('joint_position') or [])} "
            f"body_velocity={[round(x, 4) for x in velocity]}",
            flush=True,
        )
        return
    print(
        json.dumps({k: v for k, v in state.items() if k != "status_json"}, ensure_ascii=False),
        flush=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=CONFIG_DIR / "genisom_l1.yaml")
    parser.add_argument("--summary", action="store_true", help="Print compact telemetry")
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="Read telemetry without requesting motion control")
    status.add_argument("--samples", type=int, choices=range(1, 11), default=1, metavar="1..10")
    jog = commands.add_parser("jog", help="Request SDK control and send one bounded steering pulse")
    jog.add_argument("--forward", type=float, default=0.0)
    jog.add_argument("--lateral", type=float, default=0.0)
    jog.add_argument("--yaw", type=float, default=0.0)
    jog.add_argument("--duration", type=float, default=0.25)
    oem = commands.add_parser("command", help="Send one named OEM high-level command")
    oem.add_argument("name", choices=sorted(OEM_COMMANDS))
    full = commands.add_parser("remote-input", help="Send one bounded full OEM SetRemote input")
    full.add_argument(
        "--axes", type=float, nargs=4, required=True, metavar=("FORWARD", "YAW", "LATERAL", "HEAD")
    )
    full.add_argument("--buttons", type=int, nargs=14, default=[0] * 14, metavar="STATE")
    full.add_argument("--duration", type=float, default=0.25)
    args = parser.parse_args()

    try:
        config = yaml.safe_load(args.config.read_text(encoding="utf-8"))
        if config["hardware"]["type"] != "genisom_l1":
            raise ValueError("Configuration must select hardware.type: genisom_l1")
        hardware = config["hardware"]["config"]
        is_native = hardware.get("backend", "native") == "native"
        wants_motion = args.command != "status"
        wants_special = args.command == "command" and args.name in RESTRICTED_COMMANDS
        wants_full_input = args.command == "remote-input"
        if is_native and wants_motion and os.environ.get("GENISOM_L1_ENABLE_MOTION") != "1":
            raise ValueError("Set GENISOM_L1_ENABLE_MOTION=1 for a supervised native action")
        if is_native and wants_special and os.environ.get("GENISOM_L1_ENABLE_SPECIAL") != "1":
            raise ValueError(
                "Set GENISOM_L1_ENABLE_SPECIAL=1 only for an approved OEM special action"
            )
        if is_native and wants_full_input and os.environ.get("GENISOM_L1_ENABLE_FULL_INPUT") != "1":
            raise ValueError(
                "Set GENISOM_L1_ENABLE_FULL_INPUT=1 only for approved full remote input"
            )
        if args.command == "jog":
            twist = validate_twist((args.forward, args.lateral, args.yaw, args.duration))
        if wants_full_input:
            remote = [*args.axes, *args.buttons, args.duration]
            validate_remote_input(remote)
        hardware.update(
            allow_motion=wants_motion,
            allow_special=wants_special,
            allow_full_input=wants_full_input,
        )
        adapter = RobotFactory.create_hardware_adapter(config)
        if not isinstance(adapter, GenisomL1Adapter):
            raise TypeError(f"Expected GenisomL1Adapter, got {type(adapter).__name__}")
        adapter.connect()
        try:
            state = wait_for_state(
                adapter, lambda value: value["connected"], "No L1 feedback within 5 s"
            )
            print_state(state, args.summary)
            if args.command == "status":
                for _ in range(1, args.samples):
                    time.sleep(0.30)
                    print_state(adapter.get_observation(), args.summary)
            if args.command in ("jog", "remote-input"):
                if is_native:
                    wait_for_state(
                        adapter,
                        lambda value: value.get("control_mode") in {1, 5, 6},
                        "L1 has not reported standing or movement mode; use the original controls to stand it up first",
                    )
                adapter.send_action({"primitive": "arm", "timestamp": time.time_ns() // 1_000_000})
                try:
                    armed_state = wait_for_state(
                        adapter,
                        lambda value: value["armed"],
                        "L1 SDK control mode was not confirmed",
                    )
                    print_state(armed_state, args.summary)
                    motion_action = (
                        {"twist": twist} if args.command == "jog" else {"remote": remote}
                    )
                    adapter.send_action({**motion_action, "timestamp": time.time_ns() // 1_000_000})
                    print(
                        "JOG_SENT: bounded input issued; observe the robot for physical confirmation",
                        flush=True,
                    )
                    time.sleep(args.duration + 0.15)
                finally:
                    adapter.send_action({"primitive": "stop"})
                    print(
                        "STOP_REQUESTED: neutral input requested; observe the robot for physical confirmation",
                        flush=True,
                    )
                print_state(adapter.get_observation(), args.summary)
            if args.command == "command":
                adapter.send_action({"primitive": "arm", "timestamp": time.time_ns() // 1_000_000})
                arm_state = wait_for_state(
                    adapter, lambda value: value["armed"], "L1 SDK control mode was not confirmed"
                )
                print_state(arm_state, args.summary)
                if args.name != "sdk_control_right":
                    adapter.send_action(
                        {"primitive": args.name, "timestamp": time.time_ns() // 1_000_000}
                    )
                    print(
                        f"OEM_COMMAND_SENT: {args.name}; check device feedback before the next action",
                        flush=True,
                    )
                    time.sleep(0.30)
                    print_state(adapter.get_observation(), args.summary)
        finally:
            adapter.disconnect()
    except KeyboardInterrupt:
        return 130
    except (KeyError, OSError, RuntimeError, ValueError, yaml.YAMLError) as exc:
        parser.exit(1, f"genisom-l1: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
