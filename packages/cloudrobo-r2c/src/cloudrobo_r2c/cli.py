"""Click command group for the R2C data-plane SDK, registered via cloudrobo.groups."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import as_file, files
from pathlib import Path

import click

# Directory inside the package that holds the shipped example configs.
_PACKAGE_CONFIG_DIRNAME = "config"


@click.group()
def r2c() -> None:
    """R2C (Robot-to-Cloud) data-plane SDK commands."""
    pass


# 启动 R2C 客户端 cloudrobo r2c client 命令
# add_help_option=False：禁用 click 自身 --help，让 --help 透传给底层
# argparse，从而显示 argparse 定义的完整参数（--bundle/--robot-config 等）。
@r2c.command(
    "client",
    context_settings={"ignore_unknown_options": True},
    add_help_option=False,
)
@click.argument("argv", nargs=-1, type=click.UNPROCESSED)
def client(argv: tuple[str, ...]) -> None:
    """Run the R2C client (robot side, long-running).

    All extra arguments are forwarded to the underlying argparse entry point.
    Example: cloudrobo r2c client --client-config config/client_config.yaml --robot-config config/robot_dummy_config.yaml
    """
    from .cloudroboclient import main as client_main

    client_main(list(argv))


@contextmanager
def _package_config_dir() -> Iterator[Path]:
    """Yield a real filesystem path to the ``config`` dir shipped in the package.

    ``importlib.resources.as_file`` keeps this working even when the package is
    imported from a zip, where ``__file__`` based paths are not usable.
    """
    with as_file(files("cloudrobo_r2c") / _PACKAGE_CONFIG_DIRNAME) as path:
        yield Path(path)


@r2c.command("export-config")
@click.option(
    "--dest",
    default="config",
    show_default=True,
    type=click.Path(file_okay=False, dir_okay=True, path_type=Path),
    help="导出目标目录。",
)
@click.option("--force", is_flag=True, help="目标目录已存在时覆盖。")
@click.option("--list", "list_only", is_flag=True, help="仅列出包内预置配置文件，不复制。")
def export_config(dest: Path, force: bool, list_only: bool) -> None:
    """把随包分发的预置 config 目录复制到本地，便于修改。

    整目录复制（保留子目录与相对引用）。目标已存在时默认报错，加 --force 才覆盖。

    Example: cloudrobo r2c export-config --dest config
    """
    with _package_config_dir() as src:
        if not src.is_dir():
            raise click.ClickException(f"包内未找到 config 目录: {src}")

        entries = sorted(p for p in src.rglob("*") if p.is_file())

        if list_only:
            for entry in entries:
                click.echo(entry.relative_to(src).as_posix())
            click.echo(f"共 {len(entries)} 个文件，来源: {src}")
            return

        if dest.exists():
            if not dest.is_dir():
                raise click.ClickException(f"目标已存在且不是目录: {dest}")
            if not force:
                raise click.ClickException(f"目标目录已存在: {dest}（如需覆盖请加 --force）")
            shutil.rmtree(dest)

        try:
            shutil.copytree(src, dest)
        except OSError as exc:
            raise click.ClickException(f"导出失败: {exc}") from exc

        click.echo(f"已导出 {len(entries)} 个文件: {src} -> {dest.resolve()}")
        click.echo("提示: 修改该目录下的配置即可生效（当前工作目录优先于包内配置）。")
