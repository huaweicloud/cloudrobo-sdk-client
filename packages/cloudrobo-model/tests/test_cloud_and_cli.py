"""Tests for cloud ModelPackageDownloader (presigned + OBS directory + cache) and Click CLI."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from cloudrobo_model.cloud.cli import model_package
from cloudrobo_model.cloud.downloader import (
    ISSUE_CACHE_FILENAME,
    DownloadResult,
    ModelPackageDownloader,
    _safe_extract_archive,
    _safe_extract_tar,
    download_presigned_file,
    parse_presigned_url_expires,
)
from cloudrobo_model.common.errors import (
    E_ALREADY_ISSUED,
    E_CHECKSUM,
    E_DOWNLOAD_FAILED,
    E_PERMISSION_DENIED,
    ModelEdgeError,
)
from cloudrobo_model.common.package import load_wrap, verify_checksums_v2, verify_runtime_and_table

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


def _make_tar_gz_bytes(src_dir: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path in sorted(src_dir.rglob("*")):
            if path.is_file():
                rel = path.relative_to(src_dir).as_posix()
                if rel in (
                    "CHECKSUMS.json",
                    "security/model_key_wrap.json",
                    "lib/liblicense_runtime.so",
                    "lib/device_whitebox.bin",
                ):
                    continue
                tf.add(path, arcname=rel)
    return buf.getvalue()


def _make_zip_bytes(src_dir: Path) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(src_dir.rglob("*")):
            if path.is_file():
                rel = path.relative_to(src_dir).as_posix()
                if rel in (
                    "CHECKSUMS.json",
                    "security/model_key_wrap.json",
                    "lib/liblicense_runtime.so",
                    "lib/device_whitebox.bin",
                ):
                    continue
                zf.write(path, arcname=rel)
    return buf.getvalue()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _FakePresignedResponse:
    def __init__(
        self,
        content: bytes,
        status_code: int = 200,
        headers=None,
        text: str = "",
    ) -> None:
        self._content = content
        self.status_code = status_code
        self.headers = headers or {}
        self.text = text

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, chunk_size: int = 1024):
        yield self._content


def test_downloader_3_urls_resume_checksums_and_sanitized_wrap(tmp_path: Path):
    src_pkg = build_sample_package(tmp_path / "src")
    archive_bytes = _make_tar_gz_bytes(src_pkg)
    so_bytes = (src_pkg / "lib" / "liblicense_runtime.so").read_bytes()
    bin_bytes = (src_pkg / "lib" / "device_whitebox.bin").read_bytes()

    asset_url = "https://obs.example.com/model/car-pose-ik/0.1.3/pkg.tar.gz?Sig=1"
    so_url = "https://obs.example.com/lib/liblicense_runtime.so?Sig=2"
    wbbin_url = "https://obs.example.com/lib/device_whitebox.bin?Sig=3"

    mock_http = MagicMock()
    mock_http.config = MagicMock()
    mock_http.config.get_endpoint.return_value = "http://pilot-manager.internal:8080"
    mock_http.config.verify_ssl = False
    mock_http.config.ca_bundle = ""
    mock_http.post.return_value = {
        "asset_download_url": asset_url,
        "so_download_url": so_url,
        "wbbin_download_url": wbbin_url,
        "url_expires_at": TEST_EXPIRES_AT,
        "checksum": {
            "bin": "sha256:" + _sha256_bytes(bin_bytes),
        },
        "wb_ver": "hiwb/1.0.0+wb/1",
        "kdf": make_kdf_gcm_fields(),
        "expires_at": TEST_EXPIRES_AT,
        "encrypted_at": TEST_ENCRYPTED_AT,
        "issued_at": TEST_ISSUED_AT,
        "user_id": TEST_USER_ID,
        "tenant_id": TEST_TENANT_ID,
    }

    # Pre-seed partial asset archive to verify HTTP Range resume (206)
    out_dir = tmp_path / "downloaded"
    part_path = tmp_path / ".downloaded.download" / "package.tar.gz.part"
    part_path.parent.mkdir(parents=True, exist_ok=True)
    split_at = 20
    part_path.write_bytes(archive_bytes[:split_at])

    seen_headers = {}

    def fake_get(url, headers=None, stream=True, timeout=60.0, verify=True):
        assert "Authorization" not in (headers or {})
        if url == asset_url:
            seen_headers.update(headers or {})
            return _FakePresignedResponse(archive_bytes[split_at:], status_code=206)
        if url == so_url:
            return _FakePresignedResponse(so_bytes, status_code=200)
        if url == wbbin_url:
            return _FakePresignedResponse(bin_bytes, status_code=200)
        raise AssertionError("Unexpected URL: " + url)

    fake_sess = MagicMock()
    fake_sess.get.side_effect = fake_get

    downloader = ModelPackageDownloader(http_client=mock_http, presigned_session=fake_sess)
    res = downloader.download(
        robot_id=TEST_ROBOT_ID,
        asset_id=TEST_ASSET_ID,
        version_id=TEST_VERSION_ID,
        device_id=TEST_DEVICE_ID,
        robot_sn=TEST_ROBOT_SN,
        output_dir=out_dir,
        idempotency_key="fixed-idem-key",
    )

    # Verify Idempotency-Key sent to pilot-manager
    mock_http.post.assert_called_once()
    call_kwargs = mock_http.post.call_args[1]
    assert call_kwargs["headers"]["Idempotency-Key"] == "fixed-idem-key"

    # Verify Range resume worked
    assert seen_headers.get("Range") == "bytes={0}-".format(split_at)
    assert res.checksum_file.is_file()
    verify_checksums_v2(out_dir)

    # Verify transient presigned URLs stripped and AAD context fields persisted
    wrap_raw = json.loads(
        (out_dir / "security" / "model_key_wrap.json").read_text(encoding="utf-8")
    )
    for transient in (
        "asset_download_url",
        "so_download_url",
        "wbbin_download_url",
        "url_expires_at",
    ):
        assert transient not in wrap_raw
    assert wrap_raw["robot_id"] == TEST_ROBOT_ID
    assert wrap_raw["device_id"] == TEST_DEVICE_ID

    # Downloaded package passes full wrap + runtime .so + standalone .bin verification
    wrap = load_wrap(out_dir)
    verify_runtime_and_table(out_dir, wrap, runtime_wb_ver_fn=lambda _: "hiwb/1.0.0+wb/1")


def test_downloader_rejects_bad_bin_checksum_without_touching_output(tmp_path: Path):
    src_pkg = build_sample_package(tmp_path / "src")
    archive_bytes = _make_tar_gz_bytes(src_pkg)
    so_bytes = (src_pkg / "lib" / "liblicense_runtime.so").read_bytes()

    asset_url = "https://obs.example.com/pkg.tar.gz"
    so_url = "https://obs.example.com/liblicense_runtime.so"
    wbbin_url = "https://obs.example.com/device_whitebox.bin"

    mock_http = MagicMock()
    mock_http.config = MagicMock()
    mock_http.config.get_endpoint.return_value = "https://pilot-manager.example.com"
    mock_http.config.verify_ssl = True
    mock_http.config.ca_bundle = ""
    mock_http.post.return_value = {
        "asset_download_url": asset_url,
        "so_download_url": so_url,
        "wbbin_download_url": wbbin_url,
        "checksum": {
            "bin": "sha256:" + ("f" * 64),  # mismatch
        },
        "wb_ver": "hiwb/1.0.0+wb/1",
        "kdf": make_kdf_gcm_fields(),
        "expires_at": TEST_EXPIRES_AT,
        "encrypted_at": TEST_ENCRYPTED_AT,
        "issued_at": TEST_ISSUED_AT,
        "user_id": TEST_USER_ID,
        "tenant_id": TEST_TENANT_ID,
    }

    def fake_get(url, headers=None, stream=True, timeout=60.0, verify=True):
        if url == asset_url:
            return _FakePresignedResponse(archive_bytes)
        if url == so_url:
            return _FakePresignedResponse(so_bytes)
        return _FakePresignedResponse(b"corrupted-wb-bin")

    fake_sess = MagicMock()
    fake_sess.get.side_effect = fake_get

    out_dir = tmp_path / "should_not_exist"
    downloader = ModelPackageDownloader(http_client=mock_http, presigned_session=fake_sess)
    with pytest.raises(ModelEdgeError) as exc:
        downloader.download(
            robot_id=TEST_ROBOT_ID,
            asset_id=TEST_ASSET_ID,
            version_id=TEST_VERSION_ID,
            device_id=TEST_DEVICE_ID,
            robot_sn=TEST_ROBOT_SN,
            output_dir=out_dir,
        )
    assert exc.value.code == E_CHECKSUM
    assert not out_dir.exists()


def test_downloader_maps_403_to_permission_denied(tmp_path: Path):
    mock_http = MagicMock()
    mock_http.config = MagicMock()
    mock_http.config.get_endpoint.return_value = "https://pilot-manager.example.com"
    err = RuntimeError("Request failed (403): PERMISSION_DENIED")
    mock_http.post.side_effect = err

    downloader = ModelPackageDownloader(http_client=mock_http)
    with pytest.raises(ModelEdgeError) as exc:
        downloader.download(
            robot_id=TEST_ROBOT_ID,
            asset_id=TEST_ASSET_ID,
            version_id=TEST_VERSION_ID,
            device_id=TEST_DEVICE_ID,
            robot_sn=TEST_ROBOT_SN,
            output_dir=tmp_path / "out",
        )
    assert exc.value.code == E_PERMISSION_DENIED
    assert "cloudrobo:offlineModelDeploy:download" in exc.value.message


def test_cli_model_package_download_with_device_id_file_and_json_output(
    tmp_path: Path, monkeypatch
):
    import cloudrobo_model.cloud.downloader as dl_mod

    device_file = tmp_path / "device_id.txt"
    device_file.write_text(TEST_DEVICE_ID + "\n", encoding="utf-8")
    out_dir = tmp_path / "pkg_out"
    seen = {}

    class _StubDownloader:
        def __init__(self, endpoint=None, obs_endpoint=None):
            seen["endpoint"] = endpoint
            seen["obs_endpoint"] = obs_endpoint

        def download(self, **kwargs):
            seen.update(kwargs)
            return DownloadResult(
                robot_id=kwargs["robot_id"],
                asset_id=kwargs["asset_id"],
                version_id=kwargs["version_id"],
                output_dir=kwargs["output_dir"],
                checksum_file=kwargs["output_dir"] / "CHECKSUMS.json",
                idempotency_key="idem-123",
            )

    monkeypatch.setattr(dl_mod, "ModelPackageDownloader", _StubDownloader)
    runner = CliRunner()
    r = runner.invoke(
        model_package,
        [
            "download",
            "--robot-id",
            TEST_ROBOT_ID,
            "--asset-id",
            TEST_ASSET_ID,
            "--version-id",
            TEST_VERSION_ID,
            "--device-id-file",
            str(device_file),
            "--robot-sn",
            TEST_ROBOT_SN,
            "--output-dir",
            str(out_dir),
            "--obs-endpoint",
            "https://obs.example.com",
            "--json-output",
        ],
    )
    assert r.exit_code == 0, r.output
    assert seen["device_id"] == TEST_DEVICE_ID
    assert seen["obs_endpoint"] == "https://obs.example.com"
    data = json.loads(r.output)
    assert data["asset_id"] == TEST_ASSET_ID
    assert data["idempotency_key"] == "idem-123"


def test_cli_model_package_requires_device_id(tmp_path: Path):
    runner = CliRunner()
    r = runner.invoke(
        model_package,
        [
            "download",
            "--robot-id",
            TEST_ROBOT_ID,
            "--asset-id",
            TEST_ASSET_ID,
            "--version-id",
            TEST_VERSION_ID,
            "--robot-sn",
            TEST_ROBOT_SN,
            "--output-dir",
            str(tmp_path / "out"),
        ],
    )
    assert r.exit_code != 0
    assert "device-id" in r.output.lower() or "设备指纹" in r.output


def test_downloader_rolls_back_and_cleans_staging_on_corrupt_archive(tmp_path: Path):
    corrupt_bytes = b"not-a-valid-tar-archive"
    so_bytes = b"so"
    bin_bytes = b"bin"

    asset_url = "https://obs.example.com/corrupt.tar.gz?Sig=1"
    so_url = "https://obs.example.com/liblicense_runtime.so?Sig=2"
    wbbin_url = "https://obs.example.com/device_whitebox.bin?Sig=3"

    mock_http = MagicMock()
    mock_http.config = MagicMock()
    mock_http.config.get_endpoint.return_value = "https://pilot-manager.example.com"
    mock_http.config.verify_ssl = True
    mock_http.config.ca_bundle = ""
    mock_http.post.return_value = {
        "asset_download_url": asset_url,
        "so_download_url": so_url,
        "wbbin_download_url": wbbin_url,
        "checksum": {
            "bin": "sha256:" + _sha256_bytes(bin_bytes),
        },
        "wb_ver": "hiwb/1.0.0+wb/1",
        "kdf": make_kdf_gcm_fields(),
        "expires_at": TEST_EXPIRES_AT,
        "encrypted_at": TEST_ENCRYPTED_AT,
        "issued_at": TEST_ISSUED_AT,
        "user_id": TEST_USER_ID,
        "tenant_id": TEST_TENANT_ID,
    }

    def fake_get(url, headers=None, stream=True, timeout=60.0, verify=True):
        if url == asset_url:
            return _FakePresignedResponse(corrupt_bytes)
        if url == so_url:
            return _FakePresignedResponse(so_bytes)
        return _FakePresignedResponse(bin_bytes)

    fake_sess = MagicMock()
    fake_sess.get.side_effect = fake_get

    out_dir = tmp_path / "existing_pkg"
    out_dir.mkdir(parents=True)
    sentinel = out_dir / "sentinel.txt"
    sentinel.write_text("keep-me", encoding="utf-8")

    downloader = ModelPackageDownloader(http_client=mock_http, presigned_session=fake_sess)
    with pytest.raises(ModelEdgeError):
        downloader.download(
            robot_id=TEST_ROBOT_ID,
            asset_id=TEST_ASSET_ID,
            version_id=TEST_VERSION_ID,
            device_id=TEST_DEVICE_ID,
            robot_sn=TEST_ROBOT_SN,
            output_dir=out_dir,
        )

    assert sentinel.read_text(encoding="utf-8") == "keep-me"
    leftovers = [p.name for p in tmp_path.iterdir() if ".staging." in p.name or ".bak." in p.name]
    assert leftovers == []


def test_downloader_adapts_current_server_response_format(tmp_path: Path):
    """Verify real server response shape: extensionless zip URL, empty asset/so checksum, 36B ct + salt/iterations."""
    src_pkg = build_sample_package(tmp_path / "src", wb_ver="26.1.0")
    archive_bytes = _make_zip_bytes(src_pkg)
    so_bytes = (src_pkg / "lib" / "liblicense_runtime.so").read_bytes()
    bin_bytes = (src_pkg / "lib" / "device_whitebox.bin").read_bytes()

    asset_url = "https://cloudrobo-bucket.obs.example.com:443/asset/tenant/ws/asset-id/version-id?AccessKeyId=AK&Signature=SIG"
    so_url = "https://cloudrobo-whitebox.obs.example.com:443/liblicense_runtime.so?AccessKeyId=AK&Signature=SIG"
    wbbin_url = "https://cloudrobo-whitebox.obs.example.com:443/table/tenant/dev/id/whitebox_table.bin?AccessKeyId=AK&Signature=SIG"

    mock_http = MagicMock()
    mock_http.config = MagicMock()
    mock_http.config.get_endpoint.return_value = "https://pilot-manager.example.com"
    mock_http.config.verify_ssl = False
    mock_http.config.ca_bundle = ""
    mock_http.post.return_value = {
        "asset_download_url": asset_url,
        "so_download_url": so_url,
        "wbbin_download_url": wbbin_url,
        "checksum": {
            "asset": "sha256:",
            "so": "sha256:",
            "bin": "sha256:" + _sha256_bytes(bin_bytes),
        },
        "wb_ver": "26.1.0",
        "kdf": make_kdf_gcm_fields(ct_len=36, include_salt_iterations=True),
        "expires_at": "2027-12-18 03:40:06",
        "encrypted_at": "2026-12-18 03:40:16",
        "issued_at": "2026-12-18 03:40:06",
        "user_id": TEST_USER_ID,
        "tenant_id": TEST_TENANT_ID,
    }

    def fake_get(url, headers=None, stream=True, timeout=60.0, verify=True):
        if url == asset_url:
            return _FakePresignedResponse(archive_bytes)
        if url == so_url:
            return _FakePresignedResponse(so_bytes)
        if url == wbbin_url:
            return _FakePresignedResponse(bin_bytes)
        raise AssertionError("Unexpected URL: " + url)

    fake_sess = MagicMock()
    fake_sess.get.side_effect = fake_get

    out_dir = tmp_path / "downloaded_real_format"
    downloader = ModelPackageDownloader(http_client=mock_http, presigned_session=fake_sess)
    res = downloader.download(
        robot_id=TEST_ROBOT_ID,
        asset_id=TEST_ASSET_ID,
        version_id=TEST_VERSION_ID,
        device_id=TEST_DEVICE_ID,
        robot_sn=TEST_ROBOT_SN,
        output_dir=out_dir,
    )

    assert res.checksum_file.is_file()
    verify_checksums_v2(out_dir)

    wrap = load_wrap(out_dir)
    assert wrap.wb_ver == "26.1.0"
    assert len(wrap.wrap_blob) == 5 + 12 + 16 + 36
    assert wrap.kdf_salt is not None and len(wrap.kdf_salt) == 16
    assert wrap.kdf_iterations == 10000
    verify_runtime_and_table(out_dir, wrap, runtime_wb_ver_fn=lambda _: "26.1.0")


class _FakeObsClient:
    def __init__(self, objects_by_key):
        self.objects_by_key = objects_by_key
        self.last_list_error = None
        self.last_download_error = None
        self.download_calls = []

    def list_objects(self, prefix="", max_keys=1000, bucket_name=None):
        res = []
        for key, meta in sorted(self.objects_by_key.items()):
            if key.startswith(prefix):
                data = meta["data"]
                etag = meta.get("etag")
                if etag is None and data is not None:
                    etag = '"etag-' + hashlib.sha256(data).hexdigest()[:32] + '"'
                entry = {
                    "key": key,
                    "size": meta.get("size", len(data) if data is not None else 0),
                    "etag": etag,
                }
                if "sha256" in meta:
                    entry["sha256"] = meta["sha256"]
                res.append(entry)
        return res

    def download_file(
        self, obs_path, local_path, bucket_name=None, enable_checkpoint=True, part_size=5242880
    ):
        self.download_calls.append((bucket_name, obs_path))
        meta = self.objects_by_key.get(obs_path)
        if not meta or meta.get("fail"):
            self.last_download_error = {"status": 404, "error_code": "NoSuchKey"}
            return False
        Path(local_path).parent.mkdir(parents=True, exist_ok=True)
        Path(local_path).write_bytes(meta["data"])
        return True


def test_downloader_obs_directory_lists_and_downloads_assets_with_etag(tmp_path: Path):
    src_pkg = build_sample_package(tmp_path / "src", wb_ver="26.1.0")
    so_bytes = (src_pkg / "lib" / "liblicense_runtime.so").read_bytes()
    bin_bytes = (src_pkg / "lib" / "device_whitebox.bin").read_bytes()

    obs_prefix = "asset/t1/w1/{0}/{1}/".format(TEST_ASSET_ID, TEST_VERSION_ID)
    obs_objects = {obs_prefix: {"data": b"", "size": 0}}
    for path in sorted(src_pkg.rglob("*")):
        if path.is_file():
            rel = path.relative_to(src_pkg).as_posix()
            if rel in (
                "CHECKSUMS.json",
                "security/model_key_wrap.json",
                "lib/liblicense_runtime.so",
                "lib/device_whitebox.bin",
            ):
                continue
            obs_objects[obs_prefix + rel] = {"data": path.read_bytes()}

    fake_obs = _FakeObsClient(obs_objects)
    obs_url = "obs://cloudrobo-bucket/" + obs_prefix
    so_url = "https://obs.example.com/liblicense_runtime.so?Expires=2000000000&Signature=S"
    wbbin_url = "https://obs.example.com/whitebox_table.bin?Expires=2000000000&Signature=W"

    mock_http = MagicMock()
    mock_http.config = MagicMock(verify_ssl=False, ca_bundle="")
    mock_http.config.get_endpoint.return_value = "https://pilot-manager.example.com"
    mock_http.post.return_value = {
        "asset_download_url": obs_url,
        "so_download_url": so_url,
        "wbbin_download_url": wbbin_url,
        "checksum": {"bin": "sha256:" + _sha256_bytes(bin_bytes)},
        "wb_ver": "26.1.0",
        "kdf": make_kdf_gcm_fields(ct_len=36, include_salt_iterations=True),
        "expires_at": "2027-11-12 12:01:59",
        "encrypted_at": "2026-12-20 02:07:52",
        "issued_at": "2026-12-20 02:07:52",
        "user_id": TEST_USER_ID,
        "tenant_id": TEST_TENANT_ID,
    }

    def fake_get(url, headers=None, stream=True, timeout=60.0, verify=True):
        if url == so_url:
            return _FakePresignedResponse(
                so_bytes,
                headers={
                    "Content-Length": str(len(so_bytes)),
                    "ETag": '"etag-so-v1"',
                    "X-Obs-Meta-Sha256": _sha256_bytes(so_bytes),
                },
            )
        if url == wbbin_url:
            return _FakePresignedResponse(
                bin_bytes,
                headers={
                    "Content-Length": str(len(bin_bytes)),
                    "ETag": '"etag-bin-v1"',
                    "X-Obs-Meta-Sha256": _sha256_bytes(bin_bytes),
                },
            )
        raise AssertionError("Unexpected URL: " + url)

    fake_sess = MagicMock()
    fake_sess.get.side_effect = fake_get

    out_dir = tmp_path / "obs_out"
    downloader = ModelPackageDownloader(
        http_client=mock_http,
        presigned_session=fake_sess,
        obs_client=fake_obs,
        now_fn=lambda: 1700000000.0,
    )
    res = downloader.download(
        robot_id=TEST_ROBOT_ID,
        asset_id=TEST_ASSET_ID,
        version_id=TEST_VERSION_ID,
        device_id=TEST_DEVICE_ID,
        robot_sn=TEST_ROBOT_SN,
        output_dir=out_dir,
    )

    assert len(fake_obs.download_calls) >= 4
    assert res.checksum_file.is_file()
    verify_checksums_v2(out_dir)
    wrap = load_wrap(out_dir)
    verify_runtime_and_table(out_dir, wrap, runtime_wb_ver_fn=lambda _: "26.1.0")
    assert not (tmp_path / ".obs_out.download").exists()


def test_downloader_obs_directory_errors_empty_traversal_and_bad_etag(tmp_path: Path):
    base_resp = {
        "asset_download_url": "obs://bkt/asset/p/",
        "so_download_url": "https://obs.example.com/so?Expires=2000000000",
        "wbbin_download_url": "https://obs.example.com/bin?Expires=2000000000",
        "checksum": {"bin": "sha256:" + ("a" * 64)},
        "wb_ver": "26.1.0",
        "kdf": make_kdf_gcm_fields(ct_len=36, include_salt_iterations=True),
        "expires_at": TEST_EXPIRES_AT,
        "encrypted_at": TEST_ENCRYPTED_AT,
        "issued_at": TEST_ISSUED_AT,
        "user_id": TEST_USER_ID,
        "tenant_id": TEST_TENANT_ID,
    }
    mock_http = MagicMock()
    mock_http.config = MagicMock(verify_ssl=False, ca_bundle="")
    mock_http.config.get_endpoint.return_value = "https://pilot-manager.example.com"
    mock_http.post.return_value = base_resp

    # Empty OBS dir -> 404
    d_empty = ModelPackageDownloader(
        http_client=mock_http,
        obs_client=_FakeObsClient({}),
        now_fn=lambda: 1700000000.0,
    )
    with pytest.raises(ModelEdgeError) as exc_empty:
        d_empty.download(
            TEST_ROBOT_ID,
            TEST_ASSET_ID,
            TEST_VERSION_ID,
            TEST_DEVICE_ID,
            TEST_ROBOT_SN,
            tmp_path / "e1",
        )
    assert exc_empty.value.code == E_DOWNLOAD_FAILED
    assert exc_empty.value.http_status == 404

    # Path traversal key -> 400
    d_trav = ModelPackageDownloader(
        http_client=mock_http,
        obs_client=_FakeObsClient({"asset/p/../../evil.txt": {"data": b"bad"}}),
        now_fn=lambda: 1700000000.0,
    )
    with pytest.raises(ModelEdgeError) as exc_trav:
        d_trav.download(
            TEST_ROBOT_ID,
            TEST_ASSET_ID,
            TEST_VERSION_ID,
            TEST_DEVICE_ID,
            TEST_ROBOT_SN,
            tmp_path / "e2",
        )
    assert exc_trav.value.code == E_DOWNLOAD_FAILED
    assert exc_trav.value.http_status == 400

    # Bad SHA-256 metadata -> E_CHECKSUM
    d_sha = ModelPackageDownloader(
        http_client=mock_http,
        obs_client=_FakeObsClient({"asset/p/manifest.json": {"data": b"{}", "sha256": "0" * 64}}),
        now_fn=lambda: 1700000000.0,
    )
    with pytest.raises(ModelEdgeError) as exc_sha:
        d_sha.download(
            TEST_ROBOT_ID,
            TEST_ASSET_ID,
            TEST_VERSION_ID,
            TEST_DEVICE_ID,
            TEST_ROBOT_SN,
            tmp_path / "e3",
        )
    assert exc_sha.value.code == E_CHECKSUM


def test_downloader_p0_reuses_issue_cache_without_reposting_and_cleans_on_success(tmp_path: Path):
    src_pkg = build_sample_package(tmp_path / "src")
    archive_bytes = _make_tar_gz_bytes(src_pkg)
    so_bytes = (src_pkg / "lib" / "liblicense_runtime.so").read_bytes()
    bin_bytes = (src_pkg / "lib" / "device_whitebox.bin").read_bytes()

    asset_url = "https://obs.example.com/pkg.tar.gz?Expires=2000000000"
    so_url = "https://obs.example.com/liblicense_runtime.so?Expires=2000000000"
    wbbin_url = "https://obs.example.com/whitebox_table.bin?Expires=2000000000"

    mock_http = MagicMock()
    mock_http.config = MagicMock(verify_ssl=False, ca_bundle="")
    mock_http.config.get_endpoint.return_value = "https://pilot-manager.example.com"
    mock_http.post.return_value = {
        "asset_download_url": asset_url,
        "so_download_url": so_url,
        "wbbin_download_url": wbbin_url,
        "checksum": {"bin": "sha256:" + _sha256_bytes(bin_bytes)},
        "wb_ver": "hiwb/1.0.0+wb/1",
        "kdf": make_kdf_gcm_fields(),
        "expires_at": TEST_EXPIRES_AT,
        "encrypted_at": TEST_ENCRYPTED_AT,
        "issued_at": TEST_ISSUED_AT,
        "user_id": TEST_USER_ID,
        "tenant_id": TEST_TENANT_ID,
    }

    fail_bin = {"should_fail": True}
    so_get_count = {"n": 0}

    def fake_get(url, headers=None, stream=True, timeout=60.0, verify=True):
        if url == asset_url:
            return _FakePresignedResponse(archive_bytes)
        if url == so_url:
            so_get_count["n"] += 1
            return _FakePresignedResponse(so_bytes)
        if url == wbbin_url:
            if fail_bin["should_fail"]:
                xml = (
                    "<Error><Code>NoSuchKey</Code><Message>The specified key does not exist.</Message>"
                    "<RequestId>REQ-404-BIN</RequestId></Error>"
                )
                return _FakePresignedResponse(b"", status_code=404, text=xml)
            return _FakePresignedResponse(bin_bytes)
        raise AssertionError("Unexpected URL: " + url)

    fake_sess = MagicMock()
    fake_sess.get.side_effect = fake_get

    out_dir = tmp_path / "retry_pkg"
    downloader = ModelPackageDownloader(
        http_client=mock_http,
        presigned_session=fake_sess,
        now_fn=lambda: 1700000000.0,
    )

    # First attempt fails on wbbin 404 -> preserves issue_response.json & accurate 404 OBS error
    with pytest.raises(ModelEdgeError) as exc:
        downloader.download(
            TEST_ROBOT_ID, TEST_ASSET_ID, TEST_VERSION_ID, TEST_DEVICE_ID, TEST_ROBOT_SN, out_dir
        )
    assert exc.value.code == E_DOWNLOAD_FAILED
    assert exc.value.http_status == 404
    assert "device_whitebox.bin" in exc.value.message
    assert "NoSuchKey" in exc.value.message
    assert "REQ-404-BIN" in exc.value.message
    assert not out_dir.exists()
    assert (tmp_path / ".retry_pkg.download" / ISSUE_CACHE_FILENAME).is_file()

    # Second attempt succeeds WITHOUT calling POST /model-packages again (no SN burn!)
    fail_bin["should_fail"] = False
    res = downloader.download(
        TEST_ROBOT_ID, TEST_ASSET_ID, TEST_VERSION_ID, TEST_DEVICE_ID, TEST_ROBOT_SN, out_dir
    )
    assert mock_http.post.call_count == 1
    assert so_get_count["n"] == 1
    assert res.checksum_file.is_file()
    assert not (tmp_path / ".retry_pkg.download").exists()


def test_downloader_p0_409_conflict_maps_to_already_issued_and_cleans_empty_cache(tmp_path: Path):
    from cloudrobo_core.sdk.exceptions import ResourceConflictError

    mock_http = MagicMock()
    mock_http.config = MagicMock(verify_ssl=False, ca_bundle="")
    mock_http.config.get_endpoint.return_value = "https://pilot-manager.example.com"
    mock_http.post.side_effect = ResourceConflictError(
        "[CloudRobo.04011042] Robot SN SN-Z200-004 already issued.; solution: contact ops"
    )

    out_dir = tmp_path / "conflict_pkg"
    downloader = ModelPackageDownloader(http_client=mock_http)
    with pytest.raises(ModelEdgeError) as exc:
        downloader.download(
            TEST_ROBOT_ID, TEST_ASSET_ID, TEST_VERSION_ID, TEST_DEVICE_ID, TEST_ROBOT_SN, out_dir
        )
    assert exc.value.code == E_ALREADY_ISSUED
    assert exc.value.http_status == 409
    assert "CloudRobo.04011042" in exc.value.message
    assert "contact ops" in exc.value.message
    assert not (tmp_path / ".conflict_pkg.download").exists()


def test_presigned_ttl_expiry_and_content_length_and_etag_checks(tmp_path: Path):
    expired_url = "https://obs.example.com/so?Expires=1700000000&Signature=S"
    assert parse_presigned_url_expires(expired_url) == 1700000000

    # Pre-flight expired URL rejected with 403 without hitting network
    fake_sess = MagicMock()
    with pytest.raises(ModelEdgeError) as exc_exp:
        download_presigned_file(
            expired_url,
            tmp_path / "so",
            session=fake_sess,
            label="liblicense_runtime.so",
            now_fn=lambda: 1700000100.0,
        )
    assert exc_exp.value.http_status == 403
    assert exc_exp.value.details.get("url_expired") is True
    assert fake_sess.get.call_count == 0

    # Truncated Content-Length rejected
    valid_url = "https://obs.example.com/so?Expires=2000000000&Signature=S"
    fake_sess.get.return_value = _FakePresignedResponse(b"abc", headers={"Content-Length": "10"})
    with pytest.raises(ModelEdgeError) as exc_trunc:
        download_presigned_file(
            valid_url,
            tmp_path / "trunc_so",
            session=fake_sess,
            label="liblicense_runtime.so",
            now_fn=lambda: 1700000000.0,
        )
    assert "truncated" in exc_trunc.value.message.lower()
    assert (tmp_path / "trunc_so.part").is_file()

    # Bad SHA-256 header rejected with E_CHECKSUM
    fake_sess.get.return_value = _FakePresignedResponse(
        b"payload",
        headers={"Content-Length": "7", "X-Obs-Meta-Sha256": "f" * 64},
    )
    with pytest.raises(ModelEdgeError) as exc_sha:
        download_presigned_file(
            valid_url,
            tmp_path / "bad_sha",
            session=fake_sess,
            label="liblicense_runtime.so",
            now_fn=lambda: 1700000000.0,
        )
    assert exc_sha.value.code == E_CHECKSUM

    # Resume ETag drift on HTTP 206 rejected with E_CHECKSUM
    (tmp_path / "drift.part").write_bytes(b"pay")
    (tmp_path / "drift.part.etag").write_text("etag-v1", encoding="utf-8")
    fake_sess.get.return_value = _FakePresignedResponse(
        b"load",
        status_code=206,
        headers={"Content-Length": "4", "Content-Range": "bytes 3-6/7", "ETag": '"etag-v2"'},
    )
    with pytest.raises(ModelEdgeError) as exc_drift:
        download_presigned_file(
            valid_url,
            tmp_path / "drift",
            session=fake_sess,
            label="liblicense_runtime.so",
            now_fn=lambda: 1700000000.0,
        )
    assert exc_drift.value.code == E_CHECKSUM

    fake_sess.get.return_value = _FakePresignedResponse(
        b"payload",
        headers={
            "Content-Length": "7",
            "ETag": '"' + ("f" * 32) + '-2"',
            "X-Obs-Meta-Sha256": _sha256_bytes(b"payload"),
        },
    )
    ok_path = download_presigned_file(
        valid_url,
        tmp_path / "multi_etag",
        session=fake_sess,
        label="liblicense_runtime.so",
        now_fn=lambda: 1700000000.0,
    )
    assert ok_path.read_bytes() == b"payload"


def test_revoke_api_and_cli_and_verbose_errors(tmp_path: Path, monkeypatch):
    mock_http = MagicMock()
    mock_http.config = MagicMock()
    mock_http.config.get_endpoint.return_value = "https://pilot-manager.example.com"
    mock_http.post.return_value = {"issue_id": "9", "status": "REVOKED"}

    downloader = ModelPackageDownloader(http_client=mock_http)
    res = downloader.revoke(
        robot_id=TEST_ROBOT_ID,
        asset_id=TEST_ASSET_ID,
        version_id=TEST_VERSION_ID,
        device_id=TEST_DEVICE_ID,
        reason="test",
    )
    assert res.issue_id == "9"
    assert res.status == "REVOKED"
    called_url = mock_http.post.call_args[0][0]
    called_json = mock_http.post.call_args[1]["json"]
    assert (
        called_url
        == "https://pilot-manager.example.com/v1/robots/{0}/model-packages/revoke".format(
            TEST_ROBOT_ID
        )
    )
    assert called_json == {
        "asset_id": TEST_ASSET_ID,
        "version_id": TEST_VERSION_ID,
        "device_id": TEST_DEVICE_ID,
        "reason": "test",
    }

    # CLI revoke command
    import cloudrobo_model.cloud.downloader as dl_mod

    monkeypatch.setattr(
        dl_mod, "ModelPackageDownloader", lambda endpoint=None, obs_endpoint=None: downloader
    )
    runner = CliRunner()
    r = runner.invoke(
        model_package,
        [
            "revoke",
            "--robot-id",
            TEST_ROBOT_ID,
            "--asset-id",
            TEST_ASSET_ID,
            "--version-id",
            TEST_VERSION_ID,
            "--device-id",
            TEST_DEVICE_ID,
            "--reason",
            "test",
            "--json-output",
        ],
    )
    assert r.exit_code == 0, r.output
    out = json.loads(r.output)
    assert out["issue_id"] == "9"
    assert out["status"] == "REVOKED"

    # CLI --verbose prints details & traceback on ModelEdgeError
    class _FailingDownloader:
        def __init__(self, endpoint=None, obs_endpoint=None):
            pass

        def download(self, **kwargs):
            raise ModelEdgeError(
                E_ALREADY_ISSUED,
                "Robot SN already issued",
                http_status=409,
                details={"server_error": "CloudRobo.04011042"},
            )

    monkeypatch.setattr(dl_mod, "ModelPackageDownloader", _FailingDownloader)
    r_err = runner.invoke(
        model_package,
        [
            "download",
            "--robot-id",
            TEST_ROBOT_ID,
            "--asset-id",
            TEST_ASSET_ID,
            "--version-id",
            TEST_VERSION_ID,
            "--device-id",
            TEST_DEVICE_ID,
            "--robot-sn",
            TEST_ROBOT_SN,
            "--output-dir",
            str(tmp_path / "out"),
            "--verbose",
        ],
    )
    assert r_err.exit_code == 1
    assert "[E_ALREADY_ISSUED]" in r_err.output
    assert "CloudRobo.04011042" in r_err.output
    assert "Traceback" in r_err.output


def test_obs_endpoint_resolved_from_config_template_without_hardcoded_domain(monkeypatch):
    import sys
    import types

    from cloudrobo_model.cloud.downloader import _extract_region_from_endpoint

    mock_http = MagicMock()
    mock_http.config = MagicMock()
    mock_http.config.ak = "test-ak"
    mock_http.config.sk = "test-sk"
    mock_http.config.region = "cn-southwest-2"
    mock_http.config.endpoints = {
        "cloudrobo-service": "https://cloudrobo.{region}.cloud.example.org",
        "cloudrobo-obs": "https://obs.{region}.cloud.example.org",
    }

    assert (
        _extract_region_from_endpoint(
            "https://pilot-manager.cn-north-4.cloud.example.org", mock_http.config
        )
        == "cn-north-4"
    )

    captured = {}

    class _DummyOBSClient:
        def __init__(self, cfg, bucket_name=None, endpoint=None):
            captured["cfg"] = cfg
            captured["obs_ep"] = endpoint
            captured["bucket"] = bucket_name

    fake_obs_mod = types.ModuleType("cloudrobo_core.sdk.obs_client")
    fake_obs_mod.OBSClient = _DummyOBSClient
    monkeypatch.setitem(sys.modules, "cloudrobo_core.sdk.obs_client", fake_obs_mod)
    monkeypatch.delenv("CLOUDROBO_OBS_ENDPOINT", raising=False)
    monkeypatch.delenv("CLOUDROBO_ENDPOINT_CLOUDROBO_OBS", raising=False)

    downloader = ModelPackageDownloader(
        http_client=mock_http,
        endpoint="https://pilot-manager.cn-north-4.cloud.example.org",
    )
    _, should_close = downloader._get_obs_client("my-bucket")
    assert should_close is True
    assert captured["cfg"] is mock_http.config
    assert captured["obs_ep"] == "https://obs.cn-north-4.cloud.example.org"
    assert captured["bucket"] == "my-bucket"


def test_obs_endpoint_inferred_from_presigned_url_without_proxy(monkeypatch):
    import sys
    import types

    from cloudrobo_model.cloud.downloader import _extract_obs_endpoint_from_presigned_url

    assert (
        _extract_obs_endpoint_from_presigned_url(
            "https://bkt-1.obs.cn-north-7.private.example.org/lib/liblicense_runtime.so?Expires=1"
        )
        == "https://obs.cn-north-7.private.example.org"
    )
    assert (
        _extract_obs_endpoint_from_presigned_url(
            "https://obs.cn-north-7.private.example.org/bkt-1/lib/liblicense_runtime.so?Expires=1"
        )
        == "https://obs.cn-north-7.private.example.org"
    )

    mock_http = MagicMock()
    mock_http.config = MagicMock(
        ak="ak",
        sk="sk",
        region="cn-southwest-2",
        ca_bundle="/tmp/ca.pem",
        verify_ssl=True,
        endpoints={"cloudrobo-obs": "https://obs.{region}.cloud.example.org"},
    )
    captured = {}

    class _DummyOBSClient:
        def __init__(self, cfg, bucket_name=None, endpoint=None):
            captured["cfg"] = cfg
            captured["endpoint"] = endpoint

    fake_obs_mod = types.ModuleType("cloudrobo_core.sdk.obs_client")
    fake_obs_mod.OBSClient = _DummyOBSClient
    monkeypatch.setitem(sys.modules, "cloudrobo_core.sdk.obs_client", fake_obs_mod)
    monkeypatch.delenv("CLOUDROBO_OBS_ENDPOINT", raising=False)
    monkeypatch.delenv("CLOUDROBO_ENDPOINT_CLOUDROBO_OBS", raising=False)

    downloader = ModelPackageDownloader(
        http_client=mock_http,
        endpoint="https://gallery.cn-north-7.cloud.example.org",
    )
    downloader._get_obs_client(
        "bkt-1",
        presigned_urls=(
            "https://bkt-1.obs.cn-north-7.private.example.org/lib/liblicense_runtime.so?Expires=1",
        ),
    )
    # Passes real Config directly (no _ObsConfigProxy) and prefers actual OBS domain from presigned URL
    assert captured["cfg"] is mock_http.config
    assert captured["cfg"].ca_bundle == "/tmp/ca.pem"
    assert captured["endpoint"] == "https://obs.cn-north-7.private.example.org"

    # Cross-region presigned URL (e.g. central bucket in cn-north-4) does NOT hijack cn-north-7 asset bucket
    captured.clear()
    downloader._get_obs_client(
        "bkt-1",
        presigned_urls=(
            "https://central.obs.cn-north-4.cloud.example.org/lib/liblicense_runtime.so?Expires=1",
        ),
    )
    assert captured["endpoint"] == "https://obs.cn-north-7.cloud.example.org"


def _add_tar_bytes(tf: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    tf.addfile(info, io.BytesIO(data))


def _add_tar_dir(tf: tarfile.TarFile, name: str) -> None:
    info = tarfile.TarInfo(name=name)
    info.type = tarfile.DIRTYPE
    tf.addfile(info)


def test_safe_extract_tar_extracts_valid_files_and_nested_dirs(tmp_path: Path):
    tar_path = tmp_path / "valid.tar"
    with tarfile.open(tar_path, "w") as tf:
        _add_tar_dir(tf, ".")
        _add_tar_dir(tf, "nested")
        _add_tar_dir(tf, "nested/sub")
        _add_tar_bytes(tf, "nested/sub/hello.txt", b"hello")
        _add_tar_bytes(tf, "./manifest.json", b'{"ok": true}')

    dest_tar = tmp_path / "dest_tar"
    dest_tar.mkdir()
    _safe_extract_tar(tar_path, dest_tar)
    assert (dest_tar / "nested" / "sub").is_dir()
    assert (dest_tar / "nested" / "sub" / "hello.txt").read_bytes() == b"hello"
    assert (dest_tar / "manifest.json").read_bytes() == b'{"ok": true}'

    targz_path = tmp_path / "valid.tar.gz"
    with tarfile.open(targz_path, "w:gz") as tf:
        _add_tar_dir(tf, "nested")
        _add_tar_bytes(tf, "nested/data.bin", b"abc")

    dest_archive = tmp_path / "dest_archive"
    dest_archive.mkdir()
    _safe_extract_archive(targz_path, dest_archive)
    assert (dest_archive / "nested" / "data.bin").read_bytes() == b"abc"


def test_safe_extract_tar_rejects_path_traversal_and_absolute_paths(tmp_path: Path):
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    cases = [
        "../evil.txt",
        "nested/../../evil.txt",
        "nested/../escape_segment.txt",
        "..\\evil.txt",
        str(outside_dir / "abs_evil.txt"),
        "/abs_evil.txt",
    ]
    for idx, bad_name in enumerate(cases):
        tar_path = tmp_path / "traversal_{0}.tar".format(idx)
        with tarfile.open(tar_path, "w") as tf:
            _add_tar_bytes(tf, bad_name, b"pwned")

        dest_dir = tmp_path / "dest_trav_{0}".format(idx)
        dest_dir.mkdir()
        with pytest.raises(ModelEdgeError) as exc:
            _safe_extract_tar(tar_path, dest_dir)
        assert exc.value.code == E_DOWNLOAD_FAILED
        assert bad_name in exc.value.message
        assert list(dest_dir.iterdir()) == []
        assert not (tmp_path / "evil.txt").exists()
        assert not (outside_dir / "abs_evil.txt").exists()


def test_safe_extract_tar_rejects_symlink_member(tmp_path: Path):
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    tar_path = tmp_path / "symlink.tar"
    with tarfile.open(tar_path, "w") as tf:
        info = tarfile.TarInfo(name="bad_link")
        info.type = tarfile.SYMTYPE
        info.linkname = str(outside_dir)
        tf.addfile(info)

    dest_dir = tmp_path / "dest_sym"
    dest_dir.mkdir()
    with pytest.raises(ModelEdgeError) as exc:
        _safe_extract_tar(tar_path, dest_dir)
    assert exc.value.code == E_DOWNLOAD_FAILED
    assert "bad_link" in exc.value.message
    assert not (dest_dir / "bad_link").exists()
    assert not (dest_dir / "bad_link").is_symlink()


def test_safe_extract_tar_blocks_symlink_chain_attack_without_partial_write(tmp_path: Path):
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    tar_path = tmp_path / "symlink_chain.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        _add_tar_bytes(tf, "safe_before.txt", b"should not be extracted")
        link = tarfile.TarInfo(name="link")
        link.type = tarfile.SYMTYPE
        link.linkname = str(outside_dir)
        tf.addfile(link)
        _add_tar_bytes(tf, "link/evil.txt", b"pwned")

    dest_dir = tmp_path / "dest_chain"
    dest_dir.mkdir()
    with pytest.raises(ModelEdgeError) as exc:
        _safe_extract_archive(tar_path, dest_dir)
    assert exc.value.code == E_DOWNLOAD_FAILED
    assert "link" in exc.value.message
    assert not (outside_dir / "evil.txt").exists()
    assert not (dest_dir / "safe_before.txt").exists()
    assert not (dest_dir / "link").is_symlink()


def test_safe_extract_tar_rejects_hardlink_member(tmp_path: Path):
    target = tmp_path / "target.txt"
    target.write_bytes(b"secret")
    tar_path = tmp_path / "hardlink.tar"
    with tarfile.open(tar_path, "w") as tf:
        info = tarfile.TarInfo(name="hardlink.txt")
        info.type = tarfile.LNKTYPE
        info.linkname = str(target)
        tf.addfile(info)

    dest_dir = tmp_path / "dest_hard"
    dest_dir.mkdir()
    with pytest.raises(ModelEdgeError) as exc:
        _safe_extract_tar(tar_path, dest_dir)
    assert exc.value.code == E_DOWNLOAD_FAILED
    assert "hardlink.txt" in exc.value.message
    assert not (dest_dir / "hardlink.txt").exists()


@pytest.mark.parametrize(
    "member_type,name",
    [
        (tarfile.FIFOTYPE, "bad_fifo"),
        (tarfile.CHRTYPE, "bad_chr"),
        (tarfile.BLKTYPE, "bad_blk"),
    ],
)
def test_safe_extract_tar_rejects_special_file_members(
    tmp_path: Path, member_type: bytes, name: str
):
    tar_path = tmp_path / "{0}.tar".format(name)
    with tarfile.open(tar_path, "w") as tf:
        info = tarfile.TarInfo(name=name)
        info.type = member_type
        if member_type in (tarfile.CHRTYPE, tarfile.BLKTYPE):
            info.devmajor = 1
            info.devminor = 3
        tf.addfile(info)

    dest_dir = tmp_path / "dest_{0}".format(name)
    dest_dir.mkdir()
    with pytest.raises(ModelEdgeError) as exc:
        _safe_extract_tar(tar_path, dest_dir)
    assert exc.value.code == E_DOWNLOAD_FAILED
    assert name in exc.value.message
    assert not (dest_dir / name).exists()
