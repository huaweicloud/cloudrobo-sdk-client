"""Click command group `cloudrobo model-package` (runs on networked ops host)."""

from __future__ import annotations

import json
import logging
import os
import sys
import traceback
from pathlib import Path
from typing import Optional

import click

from ..common.errors import ModelEdgeError

logger = logging.getLogger(__name__)


def _ensure_utf8_console() -> None:
    """Configure UTF-8 console encoding on Windows so Chinese messages render cleanly."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        if hasattr(sys.stdout, "isatty") and sys.stdout.isatty():
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
    except (ImportError, AttributeError, OSError) as exc:
        logger.debug("Failed to set Windows UTF-8 console code page: %s", exc)
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError) as exc:
            logger.debug("Failed to reconfigure console stream to UTF-8: %s", exc)


def _is_verbose() -> bool:
    """Detect whether --verbose / -v or CLOUDROBO_VERBOSE is enabled."""
    if "--verbose" in sys.argv or "-v" in sys.argv:
        return True
    env_val = (os.environ.get("CLOUDROBO_VERBOSE") or "").strip().lower()
    if env_val in ("1", "true", "yes"):
        return True
    ctx = click.get_current_context(silent=True)
    while ctx is not None:
        if isinstance(ctx.params, dict) and ctx.params.get("verbose"):
            return True
        ctx = ctx.parent
    return False


def _resolve_device_id(device_id: Optional[str], device_id_file: Optional[str]) -> str:
    resolved = (device_id or "").strip()
    if not resolved and device_id_file:
        text = Path(device_id_file).read_text(encoding="utf-8").strip()
        resolved = text.splitlines()[0].strip() if text else ""
    if not resolved:
        click.echo("错误: 必须通过 --device-id 或 --device-id-file 提供设备指纹", err=True)
        sys.exit(1)
    return resolved


def _exit_on_error(err: ModelEdgeError) -> None:
    click.echo("[{0}] {1}".format(err.code, err.message), err=True)
    if _is_verbose():
        if err.details:
            click.echo(
                "Details: {0}".format(json.dumps(err.details, ensure_ascii=False, default=str)),
                err=True,
            )
        traceback.print_exc()
    sys.exit(1)


@click.group(name="model-package")
def model_package() -> None:
    """离线模型包下载命令组（仅在有网运维机执行）"""
    _ensure_utf8_console()


@model_package.command("download")
@click.option("--robot-id", required=True, help="机器人 ID")
@click.option("--asset-id", required=True, help="模型资产 ID")
@click.option("--version-id", required=True, help="模型版本号")
@click.option("--device-id", default=None, help="设备指纹（64 位小写 hex）")
@click.option(
    "--device-id-file",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="从 collect_deviceid 输出的 device_id.txt 读取设备指纹",
)
@click.option("--robot-sn", required=True, help="机器人序列号（与端侧一致）")
@click.option(
    "--output-dir", required=True, type=click.Path(file_okay=False), help="离线包落盘输出目录"
)
@click.option("--endpoint", default=None, help="pilot-manager 服务地址覆盖")
@click.option("--obs-endpoint", default=None, help="OBS 服务地址覆盖（用于下载 obs:// 资产目录）")
@click.option("--idempotency-key", default=None, help="可选幂等键（默认自动生成 UUID）")
@click.option("--verbose", "-v", is_flag=True, default=False, help="输出详细错误上下文与 traceback")
@click.option("--json-output", "as_json", is_flag=True, default=False, help="以 JSON 格式输出")
def download_cmd(
    robot_id: str,
    asset_id: str,
    version_id: str,
    device_id: Optional[str],
    device_id_file: Optional[str],
    robot_sn: str,
    output_dir: str,
    endpoint: Optional[str],
    obs_endpoint: Optional[str],
    idempotency_key: Optional[str],
    verbose: bool,
    as_json: bool,
) -> None:
    """向云端申请设备绑定授权材料并下载离线模型包（生成 CHECKSUMS.json v2）"""
    _ = verbose
    resolved_device_id = _resolve_device_id(device_id, device_id_file)

    from .downloader import ModelPackageDownloader  # lazy import

    try:
        downloader = ModelPackageDownloader(endpoint=endpoint, obs_endpoint=obs_endpoint)
        result = downloader.download(
            robot_id=robot_id,
            asset_id=asset_id,
            version_id=version_id,
            device_id=resolved_device_id,
            robot_sn=robot_sn,
            output_dir=Path(output_dir),
            idempotency_key=idempotency_key,
        )
    except ModelEdgeError as e:
        _exit_on_error(e)
        return

    if as_json:
        click.echo(
            json.dumps(
                {
                    "robot_id": result.robot_id,
                    "asset_id": result.asset_id,
                    "version_id": result.version_id,
                    "output_dir": str(result.output_dir),
                    "checksum_file": str(result.checksum_file),
                    "idempotency_key": result.idempotency_key,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        click.echo(
            "Downloaded {0}@{1} -> {2}".format(
                result.asset_id, result.version_id, result.output_dir
            )
        )
        click.echo("Generated checksums: {0}".format(result.checksum_file))


@model_package.command("revoke")
@click.option("--robot-id", required=True, help="机器人 ID")
@click.option("--asset-id", required=True, help="模型资产 ID")
@click.option("--version-id", required=True, help="模型版本号")
@click.option("--device-id", default=None, help="设备指纹（64 位小写 hex）")
@click.option(
    "--device-id-file",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="从 collect_deviceid 输出的 device_id.txt 读取设备指纹",
)
@click.option("--reason", default="debug", show_default=True, help="吊销原因说明")
@click.option("--endpoint", default=None, help="pilot-manager 服务地址覆盖")
@click.option("--verbose", "-v", is_flag=True, default=False, help="输出详细错误上下文与 traceback")
@click.option("--json-output", "as_json", is_flag=True, default=False, help="以 JSON 格式输出")
def revoke_cmd(
    robot_id: str,
    asset_id: str,
    version_id: str,
    device_id: Optional[str],
    device_id_file: Optional[str],
    reason: str,
    endpoint: Optional[str],
    verbose: bool,
    as_json: bool,
) -> None:
    """吊销已签发的离线模型包授权记录（仅供调试使用；正式环境需商务协商后调用）"""
    _ = verbose
    resolved_device_id = _resolve_device_id(device_id, device_id_file)

    from .downloader import ModelPackageDownloader  # lazy import

    try:
        downloader = ModelPackageDownloader(endpoint=endpoint)
        result = downloader.revoke(
            robot_id=robot_id,
            asset_id=asset_id,
            version_id=version_id,
            device_id=resolved_device_id,
            reason=reason,
        )
    except ModelEdgeError as e:
        _exit_on_error(e)
        return

    if as_json:
        click.echo(
            json.dumps(
                {
                    "robot_id": result.robot_id,
                    "asset_id": result.asset_id,
                    "version_id": result.version_id,
                    "device_id": result.device_id,
                    "issue_id": result.issue_id,
                    "status": result.status,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        click.echo(
            "Revoked {0}@{1} (issue_id={2}, status={3})".format(
                result.asset_id, result.version_id, result.issue_id, result.status
            )
        )
