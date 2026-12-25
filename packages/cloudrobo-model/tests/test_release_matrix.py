"""Verify hw-cloudrobo-model is wired into the PyPI release matrix, version sync, and bundle wheel."""

from __future__ import annotations

import configparser
import re
import shutil
import subprocess
import sys
import zipfile
from email.parser import Parser
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]


def _read_project_name(pyproject_path: Path) -> str:
    text = pyproject_path.read_text(encoding="utf-8")
    match = re.search(r'(?m)^name\s*=\s*"([^"]+)"\s*$', text)
    assert match is not None, f"Missing project name in {pyproject_path}"
    return match.group(1)


def test_all_subpackages_registered_in_publish_matrix_and_root_bundle():
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/publish-to-pypi.yml").read_text(encoding="utf-8")
    )
    build_entries = {
        (entry["name"], entry["dir"])
        for entry in workflow["jobs"]["build"]["strategy"]["matrix"]["include"]
    }
    testpypi_pkgs = set(
        workflow["jobs"]["publish-testpypi-packages"]["strategy"]["matrix"]["package"]
    )
    pypi_pkgs = set(workflow["jobs"]["publish-pypi-packages"]["strategy"]["matrix"]["package"])
    root_pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")

    for pkg_pyproject in sorted(REPO_ROOT.glob("packages/*/pyproject.toml")):
        pkg_dir_rel = pkg_pyproject.parent.relative_to(REPO_ROOT).as_posix()
        pkg_name = _read_project_name(pkg_pyproject)
        assert (pkg_name, pkg_dir_rel) in build_entries
        assert pkg_name in testpypi_pkgs
        assert pkg_name in pypi_pkgs
        assert f'"{pkg_name}==' in root_pyproject


def test_sync_version_updates_model_package_and_companion_core(tmp_path: Path):
    (tmp_path / "packages/cloudrobo-model").mkdir(parents=True)
    root_toml = tmp_path / "pyproject.toml"
    root_toml.write_text(
        'version = "0.1.0"\ndependencies = ["hw-cloudrobo-model==0.1.0"]\n',
        encoding="utf-8",
    )
    model_toml = tmp_path / "packages/cloudrobo-model/pyproject.toml"
    model_toml.write_text(
        (REPO_ROOT / "packages/cloudrobo-model/pyproject.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / ".github/scripts/sync_version.py"),
            "0.4.0",
            "--root",
            str(tmp_path),
        ],
        check=True,
    )

    synced_model = model_toml.read_text(encoding="utf-8")
    synced_root = root_toml.read_text(encoding="utf-8")
    assert 'version = "0.4.0"' in synced_model
    assert "hw-cloudrobo-core>=0.4.0,<0.5.0" in synced_model
    assert '"hw-cloudrobo-model==0.4.0"' in synced_root


def test_model_and_bundle_wheels_expose_model_package_entry_point_and_dependency(tmp_path: Path):
    model_src = tmp_path / "cloudrobo-model"
    shutil.copytree(
        REPO_ROOT / "packages/cloudrobo-model",
        model_src,
        ignore=shutil.ignore_patterns(
            "build", "dist", "*.egg-info", "__pycache__", ".pytest_cache", ".ruff_cache"
        ),
    )
    bundle_src = tmp_path / "bundle"
    bundle_src.mkdir()
    for fname in ("pyproject.toml", "README.md", "LICENSE"):
        src_file = REPO_ROOT / fname
        if src_file.is_file():
            shutil.copy2(src_file, bundle_src / fname)

    out_dir = tmp_path / "dist"
    out_dir.mkdir()
    for pkg_dir in (model_src, bundle_src):
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from setuptools.build_meta import build_wheel; build_wheel(sys.argv[1])",
                str(out_dir),
            ],
            cwd=pkg_dir,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr

    model_whl = next(out_dir.glob("hw_cloudrobo_model-*.whl"))
    with zipfile.ZipFile(model_whl) as zf:
        ep_file = next(n for n in zf.namelist() if n.endswith(".dist-info/entry_points.txt"))
        cp = configparser.ConfigParser()
        cp.read_string(zf.read(ep_file).decode("utf-8"))
        assert (
            cp.get("cloudrobo.groups", "model-package") == "cloudrobo_model.cloud.cli:model_package"
        )

    bundle_whl = next(out_dir.glob("hw_cloudrobo_client-*.whl"))
    with zipfile.ZipFile(bundle_whl) as zf:
        meta_file = next(n for n in zf.namelist() if n.endswith(".dist-info/METADATA"))
        meta = Parser().parsestr(zf.read(meta_file).decode("utf-8"))
        requires = meta.get_all("Requires-Dist", [])
        assert any(req.startswith("hw-cloudrobo-model") for req in requires)
