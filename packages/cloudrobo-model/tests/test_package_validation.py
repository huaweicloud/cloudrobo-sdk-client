"""Unit tests for manifest, CHECKSUMS v2, units DAG, TreeMap AAD, standalone .bin, and CRWB v2."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from cloudrobo_model.common.errors import (
    E_AAD_MALFORMED,
    E_ABI_MISMATCH,
    E_CHECKSUM,
    E_NO_TABLE,
    E_NO_WRAP,
    E_RUNTIME_LOAD,
    E_TABLE_VERSION_MISMATCH,
    E_UNIT_MISMATCH,
    ModelEdgeError,
)
from cloudrobo_model.common.package import (
    CRWB_V2_FULL_LEN,
    CRWB_V2_GCM_LEN,
    assemble_crwb_v2_blob,
    build_aad_info,
    extract_wb_major_version,
    load_manifest,
    load_wrap,
    verify_abi,
    verify_checksums_v2,
    verify_runtime_and_table,
    verify_units_and_mirror,
)

from .conftest import (
    TEST_ASSET_ID,
    TEST_DEVICE_ID,
    TEST_ENCRYPTED_AT,
    TEST_EXPIRES_AT,
    TEST_ISSUED_AT,
    TEST_ROBOT_ID,
    TEST_ROBOT_SN,
    TEST_TENANT_ID,
    TEST_USER_ID,
    TEST_VERSION_ID,
    build_sample_package,
    make_kdf_gcm_fields,
)


def test_valid_package_passes_all_checks(tmp_path: Path):
    pkg = build_sample_package(tmp_path)
    manifest = load_manifest(pkg)
    verify_abi(manifest)
    verify_checksums_v2(pkg)
    ordered = verify_units_and_mirror(pkg, manifest)
    assert len(ordered) == 1
    wrap = load_wrap(pkg, manifest=manifest)
    assert len(wrap.wrap_blob) == CRWB_V2_GCM_LEN
    so_path, bin_path = verify_runtime_and_table(
        pkg, wrap, runtime_wb_ver_fn=lambda _: "hiwb/1.2.3+wb/1"
    )
    assert so_path.name == "liblicense_runtime.so"
    assert bin_path.name == "device_whitebox.bin"


def test_treemap_aad_exact_key_order_and_serialization():
    aad = build_aad_info(
        robot_id=TEST_ROBOT_ID,
        robot_sn=TEST_ROBOT_SN,
        device_id=TEST_DEVICE_ID,
        asset_id=TEST_ASSET_ID,
        version_id=TEST_VERSION_ID,
        expires_at=TEST_EXPIRES_AT,
        encrypted_at=TEST_ENCRYPTED_AT,
        issued_at=TEST_ISSUED_AT,
        user_id=TEST_USER_ID,
        tenant_id=TEST_TENANT_ID,
    )
    decoded = aad.raw_bytes.decode("utf-8")
    # Must match Java TreeMap + Jackson writeValueAsString (sorted keys, no extra spaces)
    expected = (
        '{"asset_id":"' + TEST_ASSET_ID + '",'
        '"device_id":"' + TEST_DEVICE_ID + '",'
        '"encrypted_at":"' + TEST_ENCRYPTED_AT + '",'
        '"expires_at":"' + TEST_EXPIRES_AT + '",'
        '"issued_at":"' + TEST_ISSUED_AT + '",'
        '"robot_id":"' + TEST_ROBOT_ID + '",'
        '"robot_sn":"' + TEST_ROBOT_SN + '",'
        '"tenant_id":"' + TEST_TENANT_ID + '",'
        '"user_id":"' + TEST_USER_ID + '",'
        '"version_id":"' + TEST_VERSION_ID + '"}'
    )
    assert decoded == expected

    # Missing required field -> E_AAD_MALFORMED
    with pytest.raises(ModelEdgeError) as exc:
        build_aad_info(
            robot_id="",
            robot_sn=TEST_ROBOT_SN,
            device_id=TEST_DEVICE_ID,
            asset_id=TEST_ASSET_ID,
            version_id=TEST_VERSION_ID,
            expires_at=TEST_EXPIRES_AT,
            encrypted_at=TEST_ENCRYPTED_AT,
            issued_at=TEST_ISSUED_AT,
            user_id=TEST_USER_ID,
            tenant_id=TEST_TENANT_ID,
        )
    assert exc.value.code == E_AAD_MALFORMED


def test_abi_mismatch_rejected(tmp_path: Path):
    pkg = build_sample_package(tmp_path, python_abi="cpython-399")
    manifest = load_manifest(pkg)
    with pytest.raises(ModelEdgeError) as exc:
        verify_abi(manifest)
    assert exc.value.code == E_ABI_MISMATCH


def test_abi_os_distro_compatibility(tmp_path: Path):
    pkg = build_sample_package(tmp_path)
    manifest_path = pkg / "manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["abi"]["os"] = "ubuntu-20.04"
    manifest_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    manifest = load_manifest(pkg)
    verify_abi(manifest, target_os="Linux")

    with pytest.raises(ModelEdgeError) as exc:
        verify_abi(manifest, target_os="Darwin")
    assert exc.value.code == E_ABI_MISMATCH


def test_checksums_v2_detects_tampering_and_ignores_runtime_and_table_size_drift(tmp_path: Path):
    pkg = build_sample_package(tmp_path)
    cs_path = pkg / "CHECKSUMS.json"
    cs = json.loads(cs_path.read_text(encoding="utf-8"))
    for entry in cs["files"]:
        if entry["path"] in ("lib/liblicense_runtime.so", "lib/device_whitebox.bin"):
            entry["size"] += 999
    cs_path.write_text(json.dumps(cs), encoding="utf-8")
    verify_checksums_v2(pkg)

    (pkg / "resources" / "config.yaml").write_text("tampered: true\n", encoding="utf-8")
    with pytest.raises(ModelEdgeError) as exc:
        verify_checksums_v2(pkg)
    assert exc.value.code == E_CHECKSUM


def test_units_dag_cycle_and_mirror_and_plaintext_so_redline(tmp_path: Path):
    cyclic_units = [
        {"path": "model/a.so", "level": "protected", "load": "dlopen", "depends": ["model/b.so"]},
        {"path": "model/b.so", "level": "protected", "load": "dlopen", "depends": ["model/a.so"]},
    ]
    pkg = build_sample_package(tmp_path, units=cyclic_units)
    manifest = load_manifest(pkg)
    with pytest.raises(ModelEdgeError) as exc:
        verify_units_and_mirror(pkg, manifest)
    assert exc.value.code == E_UNIT_MISMATCH

    pkg2 = build_sample_package(tmp_path / "p2")
    (pkg2 / "protected" / "model" / "extra.so.enc").write_bytes(b"extra")
    with pytest.raises(ModelEdgeError) as exc2:
        verify_units_and_mirror(pkg2, load_manifest(pkg2))
    assert exc2.value.code == E_UNIT_MISMATCH

    pkg3 = build_sample_package(tmp_path / "p3")
    (pkg3 / "include" / "leaked_algo.so").write_bytes(b"elf")
    with pytest.raises(ModelEdgeError) as exc3:
        verify_units_and_mirror(pkg3, load_manifest(pkg3))
    assert exc3.value.code == E_UNIT_MISMATCH


def test_unrecognized_load_mode_rejected(tmp_path: Path):
    bad_units = [{"path": "model/a.so", "level": "protected", "load": "magic", "depends": []}]
    pkg = build_sample_package(tmp_path, units=bad_units)
    with pytest.raises(ModelEdgeError) as exc:
        load_manifest(pkg)
    assert exc.value.code == E_UNIT_MISMATCH


def test_standalone_table_and_runtime_so_checks(tmp_path: Path):
    pkg = build_sample_package(tmp_path)
    wrap = load_wrap(pkg)

    # Major version mismatch -> E_TABLE_VERSION_MISMATCH
    with pytest.raises(ModelEdgeError) as exc:
        verify_runtime_and_table(pkg, wrap, runtime_wb_ver_fn=lambda _: "hiwb/2.0.0+wb/2")
    assert exc.value.code == E_TABLE_VERSION_MISMATCH

    # Tampered device_whitebox.bin -> E_CHECKSUM
    bin_file = pkg / "lib" / "device_whitebox.bin"
    orig_bin = bin_file.read_bytes()
    bin_file.write_bytes(b"TAMPERED_TABLE")
    with pytest.raises(ModelEdgeError) as exc_tamper:
        verify_runtime_and_table(pkg, wrap)
    assert exc_tamper.value.code == E_CHECKSUM

    # Missing device_whitebox.bin -> E_NO_TABLE
    bin_file.unlink()
    with pytest.raises(ModelEdgeError) as exc_no_bin:
        verify_runtime_and_table(pkg, wrap)
    assert exc_no_bin.value.code == E_NO_TABLE

    # Restore table, changing runtime .so bytes does NOT fail wrap checksum (so sha256 removed)
    bin_file.write_bytes(orig_bin)
    (pkg / "lib" / "liblicense_runtime.so").write_bytes(b"\x7fELF-updated-runtime-so")
    verify_runtime_and_table(pkg, wrap, runtime_wb_ver_fn=lambda _: "hiwb/1.0.0+wb/1")

    # Remove runtime .so -> E_RUNTIME_LOAD
    (pkg / "lib" / "liblicense_runtime.so").unlink()
    with pytest.raises(ModelEdgeError) as exc_no_so:
        verify_runtime_and_table(pkg, wrap)
    assert exc_no_so.value.code == E_RUNTIME_LOAD


def test_crwb_v2_assembly_and_kdf_formats():
    blob_65 = assemble_crwb_v2_blob(make_kdf_gcm_fields(include_pbkdf2=False))
    assert len(blob_65) == CRWB_V2_GCM_LEN
    assert blob_65[:5] == b"CRWB\x02"

    blob_109 = assemble_crwb_v2_blob(make_kdf_gcm_fields(include_pbkdf2=True))
    assert len(blob_109) == CRWB_V2_FULL_LEN
    assert blob_109[:5] == b"CRWB\x02"

    # Current server response format: 36B ciphertext + salt_b64 + iterations
    blob_36 = assemble_crwb_v2_blob(make_kdf_gcm_fields(ct_len=36, include_salt_iterations=True))
    assert len(blob_36) == 5 + 12 + 16 + 36
    assert blob_36[:5] == b"CRWB\x02"

    # Reject empty ciphertext or invalid iterations
    bad_ct = make_kdf_gcm_fields(ct_len=0)
    with pytest.raises(ModelEdgeError) as exc_ct:
        assemble_crwb_v2_blob(bad_ct)
    assert exc_ct.value.code == E_NO_WRAP

    bad_iter = make_kdf_gcm_fields(include_salt_iterations=True)
    bad_iter["iterations"] = 0
    with pytest.raises(ModelEdgeError) as exc_iter:
        assemble_crwb_v2_blob(bad_iter)
    assert exc_iter.value.code == E_NO_WRAP

    assert extract_wb_major_version("hiwb/1.4.2+wb/1") == "hiwb/1"
    assert extract_wb_major_version("26.1.0") == "26"
