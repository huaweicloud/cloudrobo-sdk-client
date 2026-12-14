"""UR5e minimal inference entry point, isolated from the standard client."""

from __future__ import annotations

import argparse
import logging
import threading
from contextlib import ExitStack
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import yaml
from pydantic import field_validator

from cloudrobo_r2c import cloudroboclient as edge
from cloudrobo_r2c.common.config_path import resolve_config_path
from cloudrobo_r2c.common.credential_bundle import CredentialBundleError
from cloudrobo_r2c.common.exceptions import R2CSDKError
from cloudrobo_r2c.common.robot_config_schema import HardwareConfig, RobotConfig
from cloudrobo_r2c.core.config_mapper import collect_mapping_config_errors

_ADMIT_TYPE = "ur5e_rtde_admit"
_ADAPTER = "cloudrobo_r2c.robots.ur5e.ur5e_adapter_admit.UR5eHardwareAdapter"


class AdmitHardwareConfig(HardwareConfig):
    @field_validator("type")
    @classmethod
    def _validate_hardware_type(cls, v: str) -> str:
        if v.strip().lower() == _ADMIT_TYPE:
            return _ADMIT_TYPE
        return super()._validate_hardware_type(v)


class AdmitRobotConfig(RobotConfig):
    hardware: AdmitHardwareConfig


def load_yaml(path: str | Path) -> dict[str, Any]:
    with Path(path).open(encoding="utf-8") as stream:
        config = AdmitRobotConfig.model_validate(yaml.safe_load(stream))
    data = config.model_dump(exclude_none=True)
    errors = collect_mapping_config_errors(data)
    if errors:
        raise ValueError(f"Invalid mapping rules in {path}: " + ", ".join(errors))
    return data


def _admit_config(robot_config: Mapping[str, Any]) -> dict[str, Any]:
    if robot_config.get("runtime", {}).get("minimal_infer") is not True:
        raise ValueError("ur5e_rtde_admit requires runtime.minimal_infer: true")
    config = robot_config["hardware"].get("config")
    if not isinstance(config, Mapping):
        raise ValueError("ur5e_rtde_admit requires hardware.config")
    ddpg = config.get("ddpg", {})
    if not isinstance(ddpg, Mapping):
        raise ValueError("hardware.config.ddpg must be a mapping")
    return dict(config, ddpg=dict(ddpg, enabled=True))


def build_sync_robot_client(
    *,
    robot_config: Mapping[str, Any],
    session: Any,
    hardware_class: Optional[str] = None,
    **kwargs: Any,
) -> edge.SyncRobotClient:
    hardware = robot_config["hardware"]
    if hardware["type"] != _ADMIT_TYPE or hardware_class:
        return edge.build_sync_robot_client(
            session=session, robot_config=robot_config, hardware_class=hardware_class, **kwargs
        )

    from cloudrobo_r2c.robots.ur5e.sync_client_admit import MinimalInferSyncRobotClient

    # Bind the adapter to this client without changing the shared registry.
    config = _admit_config(robot_config)
    return MinimalInferSyncRobotClient.from_config(
        session=session,
        robot_config=dict(robot_config, hardware=dict(hardware, custom_config=config)),
        hardware_class=_ADAPTER,
        **kwargs,
    )


def run_edge_client(args: argparse.Namespace) -> None:
    path = Path(resolve_config_path(args.robot_config))
    config = load_yaml(path)
    if config["hardware"]["type"] != _ADMIT_TYPE:
        edge.run_edge_client(args)
        return
    if not args.hardware_class:
        _admit_config(config)  # Validate before opening the session.
    if args.forwarder_config:
        raise ValueError("UR5e minimal inference does not support --forwarder-config")
    config["_config_dir"] = str(path.parent)
    with ExitStack() as cleanup:
        session = edge.build_session(args)
        cleanup.callback(session.close)
        client = build_sync_robot_client(
            session=session,
            robot_config=config,
            hardware_class=args.hardware_class,
            translator_class=args.translator_class,
            recorder=edge._build_recorder(args),
        )
        cleanup.callback(client.hardware_adapter.disconnect)
        cleanup.callback(client.stop)
        client.hardware_adapter.connect()
        client.start()
        edge._run_main_loop(client, threading.Event(), args)


def main(argv: Optional[Sequence[str]] = None) -> None:
    args = edge.parse_args(argv)
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if args.log_file:
        Path(args.log_file).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(args.log_file, maxBytes=100 * 1024**2, backupCount=5)
        )
    logging.basicConfig(
        level=args.log_level.upper(),
        handlers=handlers,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    try:
        run_edge_client(args)
    except KeyboardInterrupt:
        logging.info("Stopped by keyboard interrupt")
    except (R2CSDKError, CredentialBundleError, FileNotFoundError, ValueError, yaml.YAMLError) as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
