"""Shared test fixtures for building valid/tampered offline model packages."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from cloudrobo_model.common.package import (
    current_python_abi,
    generate_checksums_v2,
    sha256_file,
)

TEST_ROBOT_ID = "robot-01"
TEST_DEVICE_ID = "a" * 64
TEST_ROBOT_SN = "Z200-SN-00001"
TEST_ASSET_ID = "car-pose-ik"
TEST_VERSION_ID = "0.1.3"
TEST_EXPIRES_AT = "2027-03-31T00:00:00Z"
TEST_ENCRYPTED_AT = "2026-11-20T09:12:00Z"
TEST_ISSUED_AT = "2026-11-26T16:10:00Z"
TEST_USER_ID = "u-3f2a91c4"
TEST_TENANT_ID = "t-8c9d0e1f"


def make_kdf_gcm_fields(
    include_pbkdf2: bool = False,
    ct_len: int = 32,
    include_salt_iterations: bool = False,
) -> Dict[str, Any]:
    nonce = b"\x01" * 12
    tag = b"\x02" * 16
    ct = b"\x03" * ct_len
    res: Dict[str, Any] = {
        "alg": "AES-256-GCM",
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
        "tag_b64": base64.b64encode(tag).decode("ascii"),
    }
    if include_pbkdf2:
        res["pbkdf2_param_b64"] = base64.b64encode(b"\x04" * 44).decode("ascii")
    if include_salt_iterations:
        res["salt_b64"] = base64.b64encode(b"\x05" * 16).decode("ascii")
        res["iterations"] = 10000
    return res


def build_sample_package(
    root: Path,
    robot_id: str = TEST_ROBOT_ID,
    asset_id: str = TEST_ASSET_ID,
    version_id: str = TEST_VERSION_ID,
    python_abi: Optional[str] = None,
    device_id: str = TEST_DEVICE_ID,
    robot_sn: str = TEST_ROBOT_SN,
    expires_at: str = TEST_EXPIRES_AT,
    wb_ver: str = "hiwb/1.0.0+wb/1",
    units: Optional[List[Dict[str, Any]]] = None,
    start_sh_body: Optional[str] = None,
) -> Path:
    pkg_dir = root / "{0}-{1}".format(asset_id, version_id)
    (pkg_dir / "security").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "lib").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "protected" / "model" / "car_controller").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "include").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "resources").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "scripts").mkdir(parents=True, exist_ok=True)

    unit_list = (
        units
        if units is not None
        else [
            {
                "path": "model/car_controller/ik.so",
                "level": "protected",
                "load": "pyext",
                "module": "car_controller.ik",
                "depends": [],
            }
        ]
    )

    manifest = {
        "schema": "cloudrobo.pkg/1",
        "asset_id": asset_id,
        "version_id": version_id,
        "deployment_mode": "BARE_PROCESS",
        "abi": {
            "python_abi": python_abi or current_python_abi(),
        },
        "units": unit_list,
    }
    (pkg_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # Create encrypted unit files matching manifest
    for u in unit_list:
        if u.get("level", "protected") == "protected":
            enc_path = pkg_dir / "protected" / (u["path"] + ".enc")
            enc_path.parent.mkdir(parents=True, exist_ok=True)
            enc_path.write_bytes(b"CREN\x01" + b"\x00" * 12 + b"ciphertext" + b"\xff" * 16)

    # Standalone runtime .so and whitebox .bin
    so_path = pkg_dir / "lib" / "liblicense_runtime.so"
    so_path.write_bytes(b"\x7fELF-mock-runtime-so")

    bin_path = pkg_dir / "lib" / "device_whitebox.bin"
    bin_path.write_bytes(b"WB_TABLE_MOCK_" + b"\xaa" * 200)
    bin_sha = sha256_file(bin_path)

    wrap = {
        "robot_id": robot_id,
        "robot_sn": robot_sn,
        "device_id": device_id,
        "asset_id": asset_id,
        "version_id": version_id,
        "checksum": {
            "bin": "sha256:" + bin_sha,
        },
        "wb_ver": wb_ver,
        "kdf": make_kdf_gcm_fields(),
        "expires_at": expires_at,
        "encrypted_at": TEST_ENCRYPTED_AT,
        "issued_at": TEST_ISSUED_AT,
        "user_id": TEST_USER_ID,
        "tenant_id": TEST_TENANT_ID,
    }
    (pkg_dir / "security" / "model_key_wrap.json").write_text(
        json.dumps(wrap, indent=2), encoding="utf-8"
    )

    (pkg_dir / "resources" / "config.yaml").write_text("k: v\n", encoding="utf-8")
    start_sh = pkg_dir / "scripts" / "start.sh"
    start_sh.write_text(
        start_sh_body
        or '#!/usr/bin/env bash\nset -e\nexec python3 -c "import time, os; time.sleep(60)"\n',
        encoding="utf-8",
    )
    os.chmod(start_sh, 0o755)
    stop_sh = pkg_dir / "scripts" / "stop.sh"
    stop_sh.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    os.chmod(stop_sh, 0o755)

    generate_checksums_v2(pkg_dir)
    return pkg_dir
