"""Offline checks for config path resolution against the shipped package data."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from cloudrobo_r2c.common.config_path import package_config_dir, resolve_config_path

PKG_CONFIG = Path(package_config_dir())

pytestmark = pytest.mark.skipif(
    not PKG_CONFIG.is_dir(), reason="package config data is not installed"
)

RELATIVE_FILES = sorted(
    p.relative_to(PKG_CONFIG).as_posix() for p in PKG_CONFIG.rglob("*") if p.is_file()
)


def _resolved(path: str) -> Path:
    return Path(resolve_config_path(path)).resolve()


@pytest.mark.parametrize("rel", RELATIVE_FILES)
def test_bare_and_prefixed_paths_resolve_to_same_package_file(rel: str) -> None:
    """Every shipped config resolves with and without the ``config/`` prefix."""
    expected = (PKG_CONFIG / rel).resolve()
    assert _resolved(rel) == expected
    assert _resolved(f"config/{rel}") == expected
    assert _resolved(f"./config/{rel}") == expected


def test_nested_prefix_does_not_fall_back_to_root_file() -> None:
    """``config/<subdir>/<file>`` must not silently resolve to a same-named root file."""
    nested = PKG_CONFIG / "test_dummy" / "robot_dummy_config.yaml"
    if not nested.is_file():
        pytest.skip("nested sample config is not shipped")
    assert _resolved("config/test_dummy/robot_dummy_config.yaml") == nested.resolve()


def test_cwd_takes_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "config").mkdir()
    local = tmp_path / "config" / "robot_dummy_config.yaml"
    local.write_text("marker: local\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert _resolved("config/robot_dummy_config.yaml") == local.resolve()


def test_absolute_path_is_used_as_is(tmp_path: Path) -> None:
    existing = tmp_path / "abs.yaml"
    existing.write_text("x: 1\n", encoding="utf-8")
    assert _resolved(str(existing)) == existing.resolve()

    missing = tmp_path / "nope.yaml"
    assert resolve_config_path(str(missing)) == str(missing)


def test_missing_path_returns_nonexistent_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    out = resolve_config_path("config/does_not_exist.yaml")
    assert not os.path.isfile(out)
    # The reported path should be the prefix-stripped package candidate.
    assert out.endswith(os.path.join("config", "does_not_exist.yaml"))


def test_legacy_basename_fallback() -> None:
    """Callers using their own directory layout keep the last-resort basename lookup."""
    root_file = PKG_CONFIG / "robot_dummy_config.yaml"
    if not root_file.is_file():
        pytest.skip("sample config is not shipped")
    assert _resolved("my_own_dir/robot_dummy_config.yaml") == root_file.resolve()


def test_empty_path_is_returned_unchanged() -> None:
    assert resolve_config_path("") == ""
