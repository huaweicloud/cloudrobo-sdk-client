"""Offline model package schema, checksum, TreeMap AAD, units DAG, and CRWB v2 wrap helpers."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import platform
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .errors import (
    E_AAD_MALFORMED,
    E_ABI_MISMATCH,
    E_CHECKSUM,
    E_NO_ENC,
    E_NO_MANIFEST,
    E_NO_TABLE,
    E_NO_WRAP,
    E_RUNTIME_LOAD,
    E_TABLE_VERSION_MISMATCH,
    E_UNIT_MISMATCH,
    ModelEdgeError,
)

logger = logging.getLogger(__name__)

EXPECTED_MANIFEST_SCHEMA = "cloudrobo.pkg/1"
VALID_LOAD_MODES = frozenset({"pyext", "dlopen", "fd", "fexec"})
CRWB_MAGIC = b"CRWB"
CRWB_VERSION = 0x02
CRWB_V2_GCM_LEN = 65  # 4(MAGIC) + 1(VER) + 12(nonce) + 16(tag) + 32(ct)
CRWB_V2_FULL_LEN = 109  # 65 + 44(optional HiWBPbkdf2Param)

RUNTIME_SO_REL = "lib/liblicense_runtime.so"
WB_BIN_REL = "lib/device_whitebox.bin"

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_AAD_KEYS = (
    "asset_id",
    "device_id",
    "encrypted_at",
    "expires_at",
    "issued_at",
    "robot_id",
    "robot_sn",
    "tenant_id",
    "user_id",
    "version_id",
)


@dataclass
class UnitSpec:
    path: str
    level: str
    load: str
    module: Optional[str]
    depends: List[str]

    @property
    def enc_rel_path(self) -> str:
        return "protected/{0}.enc".format(self.path.lstrip("/"))


@dataclass
class ManifestInfo:
    schema: str
    asset_id: str
    version_id: str
    python_abi: str
    arch: Optional[str]
    os_name: Optional[str]
    deployment_mode: str
    units: List[UnitSpec]
    raw: Dict[str, Any]

    @property
    def protected_units(self) -> List[UnitSpec]:
        return [u for u in self.units if u.level == "protected"]


@dataclass
class AadInfo:
    raw_bytes: bytes
    fields: Dict[str, str]
    robot_id: str
    robot_sn: str
    device_id: str
    asset_id: str
    version_id: str
    expires_at: str
    encrypted_at: str
    issued_at: str
    user_id: str
    tenant_id: str


@dataclass
class WrapInfo:
    bin_sha256: str
    wb_ver: str
    aad: AadInfo
    wrap_blob: bytes
    raw: Dict[str, Any]
    kdf_salt: Optional[bytes] = None
    kdf_iterations: Optional[int] = None


def strip_sha256_prefix(value: str) -> str:
    text = (value or "").strip().lower()
    if text.startswith("sha256:"):
        text = text[len("sha256:") :]
    return text


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def current_python_abi() -> str:
    return "cpython-{0}{1}".format(sys.version_info.major, sys.version_info.minor)


def parse_iso8601_utc(ts: str) -> datetime:
    text = ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def extract_wb_major_version(ver: str) -> str:
    """Extract major version from wb_ver string such as 'hiwb/1.0.0+wb/1' or '1.0.0'."""
    text = (ver or "").strip()
    if not text:
        return ""
    m = re.match(r"^([A-Za-z0-9_-]+/)?(\d+)", text)
    if not m:
        return text
    prefix = m.group(1) or ""
    major = m.group(2)
    return "{0}{1}".format(prefix, major)


def build_aad_info(
    robot_id: str,
    robot_sn: str,
    device_id: str,
    asset_id: str,
    version_id: str,
    expires_at: str,
    encrypted_at: str,
    issued_at: str,
    user_id: str,
    tenant_id: str,
) -> AadInfo:
    """Build deterministic TreeMap-equivalent UTF-8 JSON AAD bytes matching Java pilot-manager."""
    fields = {
        "robot_id": (robot_id or "").strip(),
        "robot_sn": (robot_sn or "").strip(),
        "device_id": (device_id or "").strip().lower(),
        "asset_id": (asset_id or "").strip(),
        "version_id": (version_id or "").strip(),
        "expires_at": (expires_at or "").strip(),
        "encrypted_at": (encrypted_at or "").strip(),
        "issued_at": (issued_at or "").strip(),
        "user_id": (user_id or "").strip(),
        "tenant_id": (tenant_id or "").strip(),
    }

    for key in _AAD_KEYS:
        if not fields[key]:
            raise ModelEdgeError(E_AAD_MALFORMED, "Missing required AAD field: {0}".format(key))

    if not _HEX64_RE.match(fields["device_id"]):
        raise ModelEdgeError(E_AAD_MALFORMED, "AAD device_id must be 64 lowercase hex characters")

    for ts_key in ("expires_at", "encrypted_at", "issued_at"):
        try:
            parse_iso8601_utc(fields[ts_key])
        except ValueError as e:
            raise ModelEdgeError(
                E_AAD_MALFORMED,
                "AAD {0} is not valid ISO-8601: {1}".format(ts_key, e),
            )

    # Matches Java TreeMap<String, String> + Jackson writeValueAsString (key-sorted, compact UTF-8 JSON)
    raw_bytes = json.dumps(
        fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")

    return AadInfo(
        raw_bytes=raw_bytes,
        fields=fields,
        robot_id=fields["robot_id"],
        robot_sn=fields["robot_sn"],
        device_id=fields["device_id"],
        asset_id=fields["asset_id"],
        version_id=fields["version_id"],
        expires_at=fields["expires_at"],
        encrypted_at=fields["encrypted_at"],
        issued_at=fields["issued_at"],
        user_id=fields["user_id"],
        tenant_id=fields["tenant_id"],
    )


def load_manifest(package_dir: Path) -> ManifestInfo:
    manifest_path = package_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ModelEdgeError(E_NO_MANIFEST, "Missing manifest.json in {0}".format(package_dir))
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise ModelEdgeError(E_ABI_MISMATCH, "Invalid manifest.json: {0}".format(e))

    schema = str(data.get("schema", ""))
    if schema != EXPECTED_MANIFEST_SCHEMA:
        raise ModelEdgeError(
            E_ABI_MISMATCH,
            "Unsupported manifest schema: expected {0}, got {1}".format(
                EXPECTED_MANIFEST_SCHEMA, schema
            ),
        )

    asset_id = str(data.get("asset_id", "")).strip()
    version_id = str(data.get("version_id", "")).strip()
    if not asset_id or not version_id:
        raise ModelEdgeError(E_ABI_MISMATCH, "manifest.json missing asset_id or version_id")

    abi = data.get("abi") or {}
    python_abi = str(abi.get("python_abi", "")).strip()
    arch = abi.get("arch")
    os_name = abi.get("os")
    deployment_mode = str(data.get("deployment_mode", "BARE_PROCESS"))

    raw_units = data.get("units")
    if not isinstance(raw_units, list):
        raise ModelEdgeError(E_UNIT_MISMATCH, "manifest.json 'units' must be a list")

    units: List[UnitSpec] = []
    for idx, item in enumerate(raw_units):
        if not isinstance(item, dict):
            raise ModelEdgeError(
                E_UNIT_MISMATCH, "manifest.json units[{0}] must be an object".format(idx)
            )
        u_path = str(item.get("path", "")).strip()
        if not u_path or ".." in Path(u_path).parts or u_path.startswith("/"):
            raise ModelEdgeError(E_UNIT_MISMATCH, "Invalid unit path: {0!r}".format(u_path))
        level = str(item.get("level", "protected")).strip()
        load_mode = str(item.get("load", "")).strip()
        if level == "protected" and load_mode not in VALID_LOAD_MODES:
            raise ModelEdgeError(
                E_UNIT_MISMATCH,
                "Unrecognized load mode {0!r} for unit {1}; must be one of {2}".format(
                    load_mode, u_path, sorted(VALID_LOAD_MODES)
                ),
            )
        module = item.get("module")
        if module is not None:
            module = str(module).strip() or None
        depends = item.get("depends") or []
        if not isinstance(depends, list):
            raise ModelEdgeError(E_UNIT_MISMATCH, "units[{0}].depends must be a list".format(idx))
        units.append(
            UnitSpec(
                path=u_path,
                level=level,
                load=load_mode,
                module=module,
                depends=[str(d).strip() for d in depends if str(d).strip()],
            )
        )

    return ManifestInfo(
        schema=schema,
        asset_id=asset_id,
        version_id=version_id,
        python_abi=python_abi,
        arch=str(arch).strip() if arch else None,
        os_name=str(os_name).strip() if os_name else None,
        deployment_mode=deployment_mode,
        units=units,
        raw=data,
    )


_LINUX_OS_PREFIXES = frozenset(
    {
        "linux",
        "ubuntu",
        "debian",
        "centos",
        "rhel",
        "fedora",
        "alpine",
        "openeuler",
        "euleros",
        "suse",
        "opensuse",
        "arch",
        "kylin",
        "uos",
    }
)


def _normalize_os_family(os_name: str) -> str:
    text = (os_name or "").strip().lower()
    if not text:
        return ""
    head = re.split(r"[-_/\s]", text, maxsplit=1)[0]
    if head in _LINUX_OS_PREFIXES:
        return "linux"
    if head in ("darwin", "macos", "osx"):
        return "darwin"
    if head in ("windows", "win32", "win64"):
        return "windows"
    return text


def verify_abi(
    manifest: ManifestInfo,
    target_python_abi: Optional[str] = None,
    target_os: Optional[str] = None,
) -> None:
    expected_py = target_python_abi or current_python_abi()
    if manifest.python_abi and manifest.python_abi != expected_py:
        raise ModelEdgeError(
            E_ABI_MISMATCH,
            "Python ABI mismatch: package requires {0}, host is {1}".format(
                manifest.python_abi, expected_py
            ),
        )
    if manifest.os_name:
        host_os = target_os or platform.system()
        if _normalize_os_family(manifest.os_name) != _normalize_os_family(host_os):
            raise ModelEdgeError(
                E_ABI_MISMATCH,
                "OS mismatch: package requires {0}, host is {1}".format(
                    manifest.os_name, host_os
                ),
            )
    if manifest.arch:
        host_arch = platform.machine().lower()
        pkg_arch = manifest.arch.lower()
        arch_aliases = {"amd64": "x86_64", "arm64": "aarch64"}
        if arch_aliases.get(host_arch, host_arch) != arch_aliases.get(pkg_arch, pkg_arch):
            raise ModelEdgeError(
                E_ABI_MISMATCH,
                "Arch mismatch: package requires {0}, host is {1}".format(
                    manifest.arch, platform.machine()
                ),
            )


def topological_sort_units(units: List[UnitSpec]) -> List[UnitSpec]:
    """Verify unit dependency closure and acyclicity, returning topological load order."""
    by_path: Dict[str, UnitSpec] = {}
    for u in units:
        if u.path in by_path:
            raise ModelEdgeError(
                E_UNIT_MISMATCH, "Duplicate unit path in manifest: {0}".format(u.path)
            )
        by_path[u.path] = u

    for u in units:
        for dep in u.depends:
            if dep not in by_path:
                raise ModelEdgeError(
                    E_UNIT_MISMATCH,
                    "Unit {0} depends on undeclared unit {1}".format(u.path, dep),
                )

    state: Dict[str, int] = {}
    order: List[UnitSpec] = []

    def dfs(path: str) -> None:
        st = state.get(path, 0)
        if st == 1:
            raise ModelEdgeError(
                E_UNIT_MISMATCH, "Cyclic dependency detected involving unit: {0}".format(path)
            )
        if st == 2:
            return
        state[path] = 1
        for dep in by_path[path].depends:
            dfs(dep)
        state[path] = 2
        order.append(by_path[path])

    for u in units:
        if state.get(u.path, 0) == 0:
            dfs(u.path)
    return order


def verify_units_and_mirror(package_dir: Path, manifest: ManifestInfo) -> List[UnitSpec]:
    """Validate 2b (units[] closure & no plaintext algo .so) and 2c (protected/ exact mirror)."""
    ordered = topological_sort_units(manifest.units)

    expected_protected: Set[str] = set()
    for u in manifest.protected_units:
        rel_enc = u.enc_rel_path
        expected_protected.add(rel_enc)
        enc_file = package_dir / rel_enc
        if not enc_file.is_file():
            raise ModelEdgeError(
                E_UNIT_MISMATCH, "Missing protected encrypted unit: {0}".format(rel_enc)
            )

    protected_dir = package_dir / "protected"
    actual_protected: Set[str] = set()
    if protected_dir.is_dir():
        for root, _, files in os.walk(protected_dir):
            for fname in files:
                full = Path(root) / fname
                rel = full.relative_to(package_dir).as_posix()
                actual_protected.add(rel)

    extra = sorted(actual_protected - expected_protected)
    if extra:
        raise ModelEdgeError(
            E_UNIT_MISMATCH,
            "Undeclared files found under protected/: {0}".format(", ".join(extra)),
        )

    # Red line: no plaintext algorithm .so anywhere outside lib/liblicense_runtime.so
    for root, _, files in os.walk(package_dir):
        for fname in files:
            if not fname.endswith(".enc") and (fname.endswith(".so") or ".so." in fname):
                rel = (Path(root) / fname).relative_to(package_dir).as_posix()
                if rel != RUNTIME_SO_REL:
                    raise ModelEdgeError(
                        E_UNIT_MISMATCH,
                        "Plaintext algorithm .so forbidden in package: {0}".format(rel),
                    )

    return ordered


def verify_checksums_v2(package_dir: Path) -> None:
    """Validate CHECKSUMS.json v2 (sha256 for every declared file; size checked except runtime/table)."""
    checksums_path = package_dir / "CHECKSUMS.json"
    if not checksums_path.is_file():
        raise ModelEdgeError(E_CHECKSUM, "Missing CHECKSUMS.json in {0}".format(package_dir))
    try:
        with open(checksums_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise ModelEdgeError(E_CHECKSUM, "Invalid CHECKSUMS.json: {0}".format(e))

    entries: List[Tuple[str, str, Optional[int]]] = []
    files_obj = data.get("files")
    if isinstance(files_obj, list):
        for item in files_obj:
            if not isinstance(item, dict) or "path" not in item or "sha256" not in item:
                raise ModelEdgeError(E_CHECKSUM, "Malformed CHECKSUMS.json entry")
            entries.append(
                (str(item["path"]), strip_sha256_prefix(str(item["sha256"])), item.get("size"))
            )
    elif isinstance(files_obj, dict):
        for rel_path, meta in files_obj.items():
            if isinstance(meta, str):
                entries.append((str(rel_path), strip_sha256_prefix(meta), None))
            elif isinstance(meta, dict) and "sha256" in meta:
                entries.append(
                    (
                        str(rel_path),
                        strip_sha256_prefix(str(meta["sha256"])),
                        meta.get("size"),
                    )
                )
            else:
                raise ModelEdgeError(
                    E_CHECKSUM, "Malformed CHECKSUMS.json entry for {0}".format(rel_path)
                )
    else:
        raise ModelEdgeError(E_CHECKSUM, "CHECKSUMS.json missing 'files' section")

    sha_only_files = {RUNTIME_SO_REL, WB_BIN_REL}
    for rel_path, expected_sha, expected_size in entries:
        target = package_dir / rel_path
        if not target.is_file():
            raise ModelEdgeError(
                E_CHECKSUM, "File listed in CHECKSUMS.json is missing: {0}".format(rel_path)
            )
        actual_sha = sha256_file(target)
        if actual_sha != expected_sha:
            raise ModelEdgeError(
                E_CHECKSUM,
                "SHA-256 mismatch for {0}: expected {1}, got {2}".format(
                    rel_path, expected_sha, actual_sha
                ),
            )
        if expected_size is not None and rel_path not in sha_only_files:
            actual_size = target.stat().st_size
            if actual_size != int(expected_size):
                raise ModelEdgeError(
                    E_CHECKSUM,
                    "Size mismatch for {0}: expected {1}, got {2}".format(
                        rel_path, expected_size, actual_size
                    ),
                )


def generate_checksums_v2(package_dir: Path) -> Dict[str, Any]:
    """Generate CHECKSUMS.json v2 covering all files in package_dir (excluding CHECKSUMS.json itself)."""
    records: List[Dict[str, Any]] = []
    for root, dirs, files in os.walk(package_dir):
        dirs.sort()
        for fname in sorted(files):
            full = Path(root) / fname
            rel = full.relative_to(package_dir).as_posix()
            if rel == "CHECKSUMS.json":
                continue
            records.append(
                {
                    "path": rel,
                    "sha256": sha256_file(full),
                    "size": full.stat().st_size,
                }
            )
    payload = {
        "version": 2,
        "algorithm": "sha256",
        "files": records,
    }
    out_path = package_dir / "CHECKSUMS.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return payload


def _parse_kdf_pbkdf2_fields(kdf_data: Dict[str, Any]) -> Tuple[Optional[bytes], Optional[int]]:
    salt: Optional[bytes] = None
    iterations: Optional[int] = None

    raw_salt = kdf_data.get("salt_b64")
    if raw_salt is not None and str(raw_salt).strip() != "":
        try:
            salt = base64.b64decode(str(raw_salt), validate=True)
        except (TypeError, ValueError) as e:
            raise ModelEdgeError(E_NO_WRAP, "Invalid kdf salt_b64: {0}".format(e))
        if not salt:
            raise ModelEdgeError(E_NO_WRAP, "Invalid kdf salt_b64: decoded salt is empty")

    raw_iters = kdf_data.get("iterations")
    if raw_iters is not None:
        if isinstance(raw_iters, bool) or not isinstance(raw_iters, int) or raw_iters <= 0:
            raise ModelEdgeError(
                E_NO_WRAP,
                "Invalid kdf iterations: expected positive integer, got {0!r}".format(raw_iters),
            )
        iterations = raw_iters

    return salt, iterations


def assemble_crwb_v2_blob(kdf_data: Dict[str, Any]) -> bytes:
    """Assemble CRWB v2 binary blob from kdf object.

    Layout: "CRWB"(4) | 0x02(1) | nonce(12) | tag(16) | ciphertext(N>0) [+ optional pbkdf2_param(44)].
    Also validates optional PBKDF2 metadata fields (`salt_b64`, `iterations`) when present.
    """
    if not isinstance(kdf_data, dict):
        raise ModelEdgeError(E_NO_WRAP, "model_key_wrap.json missing kdf object")

    alg = str(kdf_data.get("alg", "")).strip()
    if alg != "AES-256-GCM":
        raise ModelEdgeError(
            E_NO_WRAP,
            "Unsupported wrap algorithm: expected 'AES-256-GCM', got {0!r}".format(alg),
        )

    try:
        nonce = base64.b64decode(str(kdf_data["nonce_b64"]), validate=True)
        tag = base64.b64decode(str(kdf_data["tag_b64"]), validate=True)
        ct = base64.b64decode(str(kdf_data["ciphertext_b64"]), validate=True)
    except (KeyError, TypeError, ValueError) as e:
        raise ModelEdgeError(E_NO_WRAP, "Missing or invalid kdf AES-256-GCM fields: {0}".format(e))

    if len(nonce) != 12 or len(tag) != 16 or len(ct) == 0:
        raise ModelEdgeError(
            E_NO_WRAP,
            "Invalid AES-256-GCM field lengths: nonce={0}(12) tag={1}(16) ciphertext={2}(>0)".format(
                len(nonce), len(tag), len(ct)
            ),
        )

    _parse_kdf_pbkdf2_fields(kdf_data)

    blob = CRWB_MAGIC + bytes([CRWB_VERSION]) + nonce + tag + ct
    if kdf_data.get("pbkdf2_param_b64"):
        try:
            pbkdf2_param = base64.b64decode(str(kdf_data["pbkdf2_param_b64"]), validate=True)
        except (TypeError, ValueError) as e:
            raise ModelEdgeError(E_NO_WRAP, "Invalid pbkdf2_param_b64: {0}".format(e))
        if len(pbkdf2_param) != 44:
            raise ModelEdgeError(
                E_NO_WRAP,
                "Invalid pbkdf2_param_b64 length: expected 44, got {0}".format(len(pbkdf2_param)),
            )
        blob += pbkdf2_param
    return blob


def load_wrap(package_dir: Path, manifest: Optional[ManifestInfo] = None) -> WrapInfo:
    wrap_path = package_dir / "security" / "model_key_wrap.json"
    if not wrap_path.is_file():
        raise ModelEdgeError(
            E_NO_WRAP, "Missing security/model_key_wrap.json in {0}".format(package_dir)
        )
    try:
        with open(wrap_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise ModelEdgeError(E_NO_WRAP, "Invalid model_key_wrap.json: {0}".format(e))

    checksum = data.get("checksum")
    if not isinstance(checksum, dict):
        raise ModelEdgeError(E_NO_WRAP, "model_key_wrap.json missing checksum object")
    bin_sha256 = strip_sha256_prefix(str(checksum.get("bin", "")))
    wb_ver = str(data.get("wb_ver", "")).strip()
    if not _HEX64_RE.match(bin_sha256) or not wb_ver:
        raise ModelEdgeError(
            E_NO_WRAP,
            "model_key_wrap.json missing valid checksum.bin or wb_ver",
        )

    asset_id = str(data.get("asset_id") or (manifest.asset_id if manifest else "")).strip()
    version_id = str(data.get("version_id") or (manifest.version_id if manifest else "")).strip()

    aad = build_aad_info(
        robot_id=str(data.get("robot_id", "")),
        robot_sn=str(data.get("robot_sn", "")),
        device_id=str(data.get("device_id", "")),
        asset_id=asset_id,
        version_id=version_id,
        expires_at=str(data.get("expires_at", "")),
        encrypted_at=str(data.get("encrypted_at", "")),
        issued_at=str(data.get("issued_at", "")),
        user_id=str(data.get("user_id", "")),
        tenant_id=str(data.get("tenant_id", "")),
    )
    kdf_data = data.get("kdf")
    wrap_blob = assemble_crwb_v2_blob(kdf_data)
    kdf_salt, kdf_iterations = _parse_kdf_pbkdf2_fields(kdf_data)

    return WrapInfo(
        bin_sha256=bin_sha256,
        wb_ver=wb_ver,
        aad=aad,
        wrap_blob=wrap_blob,
        raw=data,
        kdf_salt=kdf_salt,
        kdf_iterations=kdf_iterations,
    )


def verify_runtime_and_table(
    package_dir: Path,
    wrap: WrapInfo,
    runtime_wb_ver_fn: Optional[Any] = None,
) -> Tuple[Path, Path]:
    """Verify lib/liblicense_runtime.so presence/version and standalone lib/device_whitebox.bin."""
    bin_path = package_dir / WB_BIN_REL
    if not bin_path.is_file():
        raise ModelEdgeError(
            E_NO_TABLE,
            "Missing lib/device_whitebox.bin; ensure both model_key_wrap.json and whitebox table are backed up together",
        )
    actual_bin_sha = sha256_file(bin_path)
    if actual_bin_sha != wrap.bin_sha256:
        raise ModelEdgeError(
            E_CHECKSUM,
            "lib/device_whitebox.bin sha256 mismatch: expected {0}, got {1}".format(
                wrap.bin_sha256, actual_bin_sha
            ),
        )

    so_path = package_dir / RUNTIME_SO_REL
    if not so_path.is_file():
        raise ModelEdgeError(
            E_RUNTIME_LOAD,
            "Missing lib/liblicense_runtime.so in {0}".format(package_dir),
        )
    if runtime_wb_ver_fn is not None:
        runtime_ver = str(runtime_wb_ver_fn(so_path))
        if extract_wb_major_version(runtime_ver) != extract_wb_major_version(wrap.wb_ver):
            raise ModelEdgeError(
                E_TABLE_VERSION_MISMATCH,
                "Whitebox version mismatch: wrap requires {0}, runtime reports {1}".format(
                    wrap.wb_ver, runtime_ver
                ),
            )
    return so_path, bin_path


def verify_required_enc_files(package_dir: Path, manifest: ManifestInfo) -> List[Path]:
    paths: List[Path] = []
    for u in manifest.protected_units:
        enc_path = package_dir / u.enc_rel_path
        if not enc_path.is_file():
            raise ModelEdgeError(E_NO_ENC, "Missing encrypted unit: {0}".format(u.enc_rel_path))
        paths.append(enc_path)
    return paths
