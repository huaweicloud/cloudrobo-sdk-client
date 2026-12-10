"""Visible L1 telemetry inspection and supervised CloudRobo sessions."""

from __future__ import annotations

import argparse
import copy
import logging
import math
import os
import shutil
import tempfile
import time
from datetime import datetime
from pathlib import Path

import yaml

from cloudrobo_r2c import cloudroboclient
from cloudrobo_r2c.common.credential_bundle import CredentialBundleLoader
from cloudrobo_r2c.common.models.wrappers.observations import Observations
from cloudrobo_r2c.robots.robot_factory import RobotFactory

from . import CONFIG_DIR
from .evidence import (
    MODEL_RESET_READY,
    MODEL_RESET_REQUEST,
    EvidenceTranslator,
    queue_model_reset,
    review_actions,
    write_status,
)


def write_waiting_page(directory, command):
    message = "等待 L1 传感器" if command == "inspect" else "等待设备证书认证和网络连接"
    write_status(directory, message)
    (directory / "index.html").write_text(
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta http-equiv="refresh" content="2"><title>L1 联调记录</title>'
        '<main><h1>L1 联调记录</h1><p id="session">正在启动</p>'
        "<p>本页自动刷新。首条观测到达后可查看图像和位姿。</p>"
        "<p>需要输入设备口令时，请切换到启动接入客户端的终端。</p>"
        '<script src="status.js"></script></main></html>',
        encoding="utf-8",
    )


def prepare_config(args, directory):
    safety = args.command == "safety"
    stand = args.command == "stand"
    profile = args.command if safety or stand else "vln"
    source = args.config or CONFIG_DIR / f"genisom_l1_{profile}.yaml"
    config = cloudroboclient.load_yaml(source)
    required = f"genisom_l1_{profile}"
    if config["hardware"]["type"] != required:
        raise ValueError(f"This session requires hardware.type={required}")
    hardware = config["hardware"]["config"]
    if hardware.get("backend") != "native":
        raise ValueError("This entry point records real L1 hardware only")
    execute = getattr(args, "execute", False)
    site_confirmed = getattr(args, "site_confirmed", False)
    if site_confirmed and not (stand and execute):
        raise ValueError("--site-confirmed requires stand --execute")
    if execute and (not os.isatty(0) or os.getenv("GENISOM_L1_ENABLE_MOTION") != "1"):
        raise ValueError(
            "Execution requires a local foreground terminal and GENISOM_L1_ENABLE_MOTION=1"
        )
    if execute and stand:
        from .stand_adapter import foreground_tty

        if not foreground_tty():
            raise ValueError("Single stand requires a local foreground terminal")
        if (
            not site_confirmed
            and input("确认机身有支撑、周围清空且急停在手。输入 STAND 同意云端站立一次：").strip()
            != "STAND"
        ):
            raise ValueError("Local foreground single-stand approval was not received")
        hardware["stand_local_approved"] = True
    if execute and args.command == "cloud":
        if not args.yaw_encoding:
            raise ValueError("Confirm the VLN model's yaw convention with --yaw-encoding")
        hardware["yaw_encoding"] = args.yaw_encoding
    follow_xy = getattr(args, "follow_xy", False)
    if follow_xy:
        hardware.update(follow_xy=True, yaw_encoding=args.yaw_encoding or "half_angle")
    hardware.update(allow_motion=execute, allow_special=False, allow_full_input=False)
    config["runtime"]["dry_run"] = not execute
    if safety:
        if execute and not args.manifest:
            raise ValueError("--execute requires the same signed --manifest used by the publisher")
        if args.manifest:
            bundle, context = CredentialBundleLoader.load(args.bundle.expanduser())
            try:
                hardware.update(
                    safety_manifest=str(args.manifest.expanduser().resolve(strict=True)),
                    safety_project_id=bundle.identity.account_id,
                    safety_device_id=bundle.identity.robot_id,
                    safety_rounds=args.rounds,
                    safety_timeout_s=args.feedback_timeout,
                )
            finally:
                if context is not None:
                    context.cleanup()
    origin = {
        "inspect": "真机 · 本地只读",
        "cloud": "真机 · CloudRobo VLN",
        "safety": "真机 · CloudRobo 安全动作联调",
        "stand": "真机 · CloudRobo 单次站立",
    }[args.command]
    custom = {
        k: copy.deepcopy(config[k])
        for k in ("runtime", "translator", "device_to_r2c", "r2c_to_device")
    }
    custom["evidence"] = {
        "directory": str(directory),
        "source": origin,
        "follow_xy": follow_xy,
        "local_model_reset": args.command == "cloud" and not execute,
    }
    config["translator"] = {
        "type": "custom",
        "class_path": "cloudrobo_r2c.robots.genisom.l1.evidence.EvidenceTranslator",
        "custom_config": custom,
    }
    return config


def inspect(config, duration):
    adapter = RobotFactory.create_hardware_adapter(config)
    translator = EvidenceTranslator(config=config["translator"]["custom_config"])
    good = 0
    end = time.monotonic() + duration
    adapter.connect()
    try:
        while time.monotonic() < end:
            raw = adapter.get_observation()
            obs = translator.device_to_r2c(raw)
            if obs is not None:
                encoded = obs.to_protobuf().SerializeToString()
                decoded = Observations.from_protobuf(encoded)
                image = decoded.images.color["front"]
                pose = decoded.localization.odom_pose
                if (
                    not image.startswith(b"\xff\xd8")
                    or len(pose) != 7
                    or raw.get("allow_motion") is not False
                ):
                    raise ValueError(
                        "Incomplete camera/pose observation or unexpected execution gate"
                    )
                good += 1
                print(
                    f"本地真机 · R2C 编解码   id={decoded.id}   JPEG={len(image)} B   "
                    f"位置(m)={[round(x, 4) for x in pose[:3]]}   动作使能={raw['armed']}",
                    flush=True,
                )
            time.sleep(0.2)
    finally:
        adapter.disconnect()
    if not good:
        raise RuntimeError("No complete fresh JPEG + odom + IMU observation in this interval")
    print(f"本地真机只读完成，{good} 条图像与位姿通过 SDK 线上格式往返。", flush=True)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    review = sub.add_parser("review", help="离线复盘端侧航点、回读和跳过执行记录")
    review.add_argument("--actions", required=True, type=Path, help="单份端侧动作日志")
    review.add_argument("--output", required=True, type=Path, help="复盘 HTML 输出文件")
    review.add_argument("ids", nargs="+", type=int, metavar="ID", help="要复盘的观测编号")
    reset = sub.add_parser("reset-model", help="在仍连接的 Flash 空运行中准备一个新的模型会话")
    reset.add_argument("--session", type=Path, required=True, help="正在运行的端侧私有记录目录")
    for name, description in (
        ("inspect", "只读检查本机的真实相机、odom 和 SDK 观测"),
        ("cloud", "连接真实 CloudRobo VLN，默认空运行"),
        ("stand", "对接控制台单次站立操作技能，默认空运行"),
        ("safety", "连接甲方安全动作样例的独占会话，默认空运行"),
    ):
        cli = sub.add_parser(name, help=description)
        cli.add_argument(
            "--duration",
            type=float,
            default=12 if name == "inspect" else 0,
            help="会话秒数；云会话设为 0 时按 Ctrl+C 退出",
        )
        cli.add_argument("--config", type=Path)
        cli.add_argument(
            "--evidence-root",
            type=Path,
            default=Path.home() / ".local" / "state" / "genisom-r2c",
            help="本机私有记录根目录；每次运行创建新子目录",
        )
        if name != "inspect":
            cli.add_argument("--bundle", required=True, type=Path)
            cli.add_argument(
                "--execute", action="store_true", help="开启本次现场已批准的动作执行模式"
            )
            if name == "cloud":
                cli.add_argument("--yaw-encoding", choices=["full_angle", "half_angle"])
                cli.add_argument(
                    "--follow-xy",
                    action="store_true",
                    help="预览或现场确认后跟随最新 XY 航点，朝向仅记录",
                )
            elif name == "stand":
                cli.add_argument(
                    "--site-confirmed",
                    action="store_true",
                    help="配合 --execute，声明已获得本次现场单次站立许可",
                )
            elif name == "safety":
                cli.add_argument("--manifest", type=Path, help="现场签认的安全动作清单")
                cli.add_argument("--rounds", type=int, default=1)
                cli.add_argument(
                    "--feedback-timeout",
                    type=float,
                    default=30,
                    help="单阶段等待回读秒数，须大于现场签认停留时间",
                )
    args = p.parse_args(argv)
    if args.command == "reset-model":
        directory = args.session.expanduser()
        try:
            queue_model_reset(directory)
        except (OSError, ValueError) as exc:
            reset.error(str(exc))
        print(
            f"已提交换题请求。请查看预览页的复位状态  {(directory / 'index.html').resolve().as_uri()}"
        )
        return 0
    if args.command == "review":
        if any(obs_id < 0 for obs_id in args.ids):
            review.error("观测编号必须为非负整数")
        try:
            review_actions(args.actions.expanduser(), args.output.expanduser(), args.ids)
        except (OSError, ValueError) as exc:
            review.error(str(exc))
        print(f"离线复盘  {args.output.expanduser().resolve().as_uri()}")
        return 0
    if (
        not math.isfinite(args.duration)
        or args.duration < 0
        or args.command == "inspect"
        and args.duration == 0
    ):
        p.error("请输入有效的会话时长，本地检查需大于 0 秒")
    if args.command != "inspect" and not args.bundle.expanduser().is_file():
        p.error("设备接入包路径不存在")
    args.evidence_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = Path(
        tempfile.mkdtemp(
            prefix=datetime.now().strftime("%Y%m%d_%H%M%S_") + args.command + "_",
            dir=args.evidence_root,
        )
    ).resolve()
    write_waiting_page(directory, args.command)
    print(f"本机记录目录  {directory}\n可视反馈  {(directory / 'index.html').as_uri()}", flush=True)
    try:
        if args.command == "inspect":
            inspect(prepare_config(args, directory), args.duration)
        else:
            with tempfile.TemporaryDirectory(prefix="genisom-edge-") as tmp:
                # Keep the same bundle throughout authentication, even if the
                # operator moves the download while entering its passphrase.
                session_bundle = Path(tmp) / "device.zip"
                with args.bundle.expanduser().open("rb") as source, session_bundle.open(
                    "xb"
                ) as target:
                    os.fchmod(target.fileno(), 0o600)
                    shutil.copyfileobj(source, target)
                args.bundle = session_bundle
                config = prepare_config(args, directory)
                cfg = Path(tmp) / "edge.yaml"
                cfg.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
                print(
                    "SDK 即将验证设备接入包。如提示，请在此终端输入私钥口令（无回显）。", flush=True
                )
                run_client = cloudroboclient.main
                if args.command == "stand":
                    from .stand_adapter import run_cloud_client

                    run_client = run_cloud_client
                run_client(
                    [
                        "--bundle",
                        str(session_bundle),
                        "--robot-config",
                        str(cfg),
                        "--duration",
                        str(args.duration),
                        "--log-file",
                        str(directory / "sdk.log"),
                    ]
                )
    except KeyboardInterrupt:
        write_status(directory, "操作者结束会话")
        return 130
    except (OSError, ValueError, RuntimeError, SystemExit) as exc:
        write_status(directory, "会话异常结束，请查看终端诊断")
        if isinstance(exc, SystemExit):
            raise
        logging.error("%s", exc)
        return 1
    finally:
        (directory / MODEL_RESET_READY).unlink(missing_ok=True)
        (directory / MODEL_RESET_REQUEST).unlink(missing_ok=True)
    write_status(directory, "会话已结束；请按观测编号查看记录")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
