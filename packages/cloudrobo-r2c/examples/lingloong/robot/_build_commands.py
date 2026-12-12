"""Setuptools build commands for the LingLoong adapter package.

Compiles the package-local proto tree at build time (same pattern as the
official SDK's ``src/cloudrobo_r2c/_build_commands.py``):

- proto/navigation_state.proto -> models/generated/navigation_state_pb2.py

The generated pb2 is not checked in; it is (re)generated on every
install/editable-install/build so it matches the protobuf runtime.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from setuptools import Command
from setuptools.command.build_py import build_py
from setuptools.command.egg_info import egg_info

try:
    from setuptools.command.build_editable import build_editable
except ImportError:  # setuptools < 64
    build_editable = build_py  # type: ignore[assignment]


def compile_protobuf_files() -> None:
    package_root = Path(__file__).resolve().parent
    proto_dir = package_root / "proto"
    out_dir = package_root / "models" / "generated"
    out_dir.mkdir(parents=True, exist_ok=True)
    if not proto_dir.exists():
        raise FileNotFoundError(f"Proto directory not found: {proto_dir}")
    proto_files = list(proto_dir.glob("*.proto"))
    if not proto_files:
        print(f"[Build] Warning: no .proto files found in {proto_dir}")
        return

    cmd = [
        sys.executable,
        "-m",
        "grpc_tools.protoc",
        f"-I{proto_dir}",
        f"--python_out={out_dir}",
        *[str(f) for f in proto_files],
    ]
    print(f"[Build] Running: {' '.join(cmd)}")
    subprocess.check_call(cmd)
    print(f"[Build] Protobuf compilation succeeded ({proto_dir.name}).")


class CompileProtobufCommand(Command):
    description = "Compile LingLoong navigation_state protobuf"
    user_options: list[tuple[str, str | None, str]] = []

    def initialize_options(self) -> None:
        pass

    def finalize_options(self) -> None:
        pass

    def run(self) -> None:
        compile_protobuf_files()


class BuildPyWithProtobuf(build_py):
    def run(self) -> None:
        compile_protobuf_files()
        super().run()


class EggInfoWithProtobuf(egg_info):
    def run(self) -> None:
        compile_protobuf_files()
        super().run()


class BuildEditableWithProtobuf(build_editable):
    def run(self) -> None:
        compile_protobuf_files()
        super().run()
