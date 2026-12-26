"""Offline checks for the ``cloudrobo r2c export-config`` command."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from cloudrobo_r2c.cli import r2c
from cloudrobo_r2c.common.config_path import package_config_dir, resolve_config_path

PKG_CONFIG = Path(package_config_dir())

pytestmark = pytest.mark.skipif(
    not PKG_CONFIG.is_dir(), reason="package config data is not installed"
)

EXPECTED_FILES = sorted(
    p.relative_to(PKG_CONFIG).as_posix() for p in PKG_CONFIG.rglob("*") if p.is_file()
)


def _rel_files(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


@pytest.fixture()
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run each case in an empty directory so relative ``--dest`` paths are isolated."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_command_is_registered() -> None:
    assert "export-config" in r2c.commands


def test_list_only_prints_files_and_copies_nothing(workdir: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(r2c, ["export-config", "--list"])

    assert result.exit_code == 0, result.output
    listed = [line for line in result.output.splitlines() if not line.startswith("共 ")]
    assert listed == EXPECTED_FILES
    assert not (workdir / "config").exists()


def test_export_copies_whole_tree_with_identical_content(workdir: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(r2c, ["export-config"])

    assert result.exit_code == 0, result.output
    dest = workdir / "config"
    assert _rel_files(dest) == EXPECTED_FILES
    for rel in EXPECTED_FILES:
        assert (dest / rel).read_bytes() == (PKG_CONFIG / rel).read_bytes()
    assert "已导出" in result.output


def test_export_to_custom_nested_dest(workdir: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(r2c, ["export-config", "--dest", "a/b/my-config"])

    assert result.exit_code == 0, result.output
    assert _rel_files(workdir / "a/b/my-config") == EXPECTED_FILES


def test_existing_dest_requires_force_and_is_left_untouched(workdir: Path) -> None:
    runner = CliRunner()
    dest = workdir / "config"
    dest.mkdir()
    (dest / "keep.yaml").write_text("marker: local\n", encoding="utf-8")

    result = runner.invoke(r2c, ["export-config"])

    assert result.exit_code != 0
    assert "--force" in result.output
    assert _rel_files(dest) == ["keep.yaml"]
    assert (dest / "keep.yaml").read_text(encoding="utf-8") == "marker: local\n"


def test_force_overwrites_existing_dest(workdir: Path) -> None:
    runner = CliRunner()
    dest = workdir / "config"
    dest.mkdir()
    (dest / "stale.yaml").write_text("stale: true\n", encoding="utf-8")

    result = runner.invoke(r2c, ["export-config", "--force"])

    assert result.exit_code == 0, result.output
    assert _rel_files(dest) == EXPECTED_FILES
    assert not (dest / "stale.yaml").exists()


def test_existing_file_dest_is_rejected(workdir: Path) -> None:
    runner = CliRunner()
    dest = workdir / "config"
    dest.write_text("not a directory\n", encoding="utf-8")

    result = runner.invoke(r2c, ["export-config"])

    # click.Path(file_okay=False) rejects it during option parsing.
    assert result.exit_code != 0
    assert "is a file" in result.output or "不是目录" in result.output
    assert dest.is_file()
    assert dest.read_text(encoding="utf-8") == "not a directory\n"


def test_exported_copy_takes_precedence_for_config_resolution(workdir: Path) -> None:
    runner = CliRunner()
    assert runner.invoke(r2c, ["export-config"]).exit_code == 0

    resolved = Path(resolve_config_path("config/robot_dummy_config.yaml"))
    assert resolved.is_file()
    assert resolved.resolve() == (workdir / "config/robot_dummy_config.yaml").resolve()
