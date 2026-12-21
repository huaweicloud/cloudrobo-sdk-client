"""Cloud offline model package downloader (`cloudrobo model-package download`).

Uses existing hw-cloudrobo-core HttpClient (AK/SK APIG signing, env > config precedence,
existing SSL settings) for the material-issue POST with Idempotency-Key, downloads the
asset package, liblicense_runtime.so, and device_whitebox.bin via presigned URLs without
carrying AK/SK, validates integrity (Content-Length/Content-Range, single-part ETag MD5,
checksum.bin SHA-256), and atomically commits.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tarfile
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import parse_qs, urlparse

import requests

from ..common.errors import (
    E_ALREADY_ISSUED,
    E_CHECKSUM,
    E_DOWNLOAD_FAILED,
    E_MODEL_NOT_FOUND,
    E_PERMISSION_DENIED,
    ModelEdgeError,
)
from ..common.package import generate_checksums_v2, sha256_file, strip_sha256_prefix

logger = logging.getLogger(__name__)

REQUIRED_IAM_ACTION = "cloudrobo:offlineModelDeploy:download"
DEFAULT_SERVICE_KEY = "cloudrobo-service"

_MD5_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+)$", re.IGNORECASE)

_TRANSIENT_WRAP_FIELDS = frozenset(
    {
        "asset_download_url",
        "so_download_url",
        "wbbin_download_url",
        "url_expires_at",
    }
)


@dataclass
class DownloadResult:
    robot_id: str
    asset_id: str
    version_id: str
    output_dir: Path
    checksum_file: Path
    idempotency_key: str


def _md5_file(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _extract_single_part_md5_etag(etag: Optional[str]) -> Optional[str]:
    """Return 32-hex lowercase MD5 if ETag is a single-part upload ETag (no '-N' suffix)."""
    if not etag:
        return None
    clean = str(etag).strip().strip('"').strip("'").lower()
    if _MD5_HEX32_RE.match(clean):
        return clean
    return None


def _verify_file_etag(file_path: Path, etag: Optional[str], label: str) -> None:
    expected_md5 = _extract_single_part_md5_etag(etag)
    if not expected_md5:
        return
    actual_md5 = _md5_file(file_path)
    if actual_md5 != expected_md5:
        raise ModelEdgeError(
            E_CHECKSUM,
            "Downloaded {0} ETag/MD5 mismatch: expected {1}, got {2}".format(
                label, expected_md5, actual_md5
            ),
            http_status=422,
            details={"artifact": label, "expected_md5": expected_md5, "actual_md5": actual_md5},
        )


def _get_header_ci(headers: Any, name: str) -> Optional[str]:
    if not headers or not hasattr(headers, "items"):
        return None
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v) if v is not None else None
    return None


def _parse_content_range_total(header_val: Optional[str]) -> Optional[int]:
    if not header_val:
        return None
    m = _CONTENT_RANGE_RE.match(header_val.strip())
    if not m:
        return None
    return int(m.group(3))


def parse_presigned_url_expires(url: str) -> Optional[int]:
    """Extract Unix expiration timestamp from OBS/S3 presigned URL query parameters."""
    if not url:
        return None
    try:
        parsed = urlparse(str(url))
        qs = {k.lower(): v for k, v in parse_qs(parsed.query).items()}
    except Exception:
        return None

    expires_vals = qs.get("expires")
    if expires_vals:
        try:
            return int(expires_vals[0])
        except (ValueError, TypeError):
            pass

    amz_date_vals = qs.get("x-amz-date")
    amz_exp_vals = qs.get("x-amz-expires")
    if amz_date_vals and amz_exp_vals:
        try:
            dt = datetime.strptime(amz_date_vals[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            return int(dt.timestamp()) + int(amz_exp_vals[0])
        except (ValueError, TypeError):
            pass
    return None


def _format_utc_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_obs_xml_error(body: str) -> Dict[str, str]:
    """Extract OBS XML error fields (Code, Message, RequestId) if present."""
    if not body or "<" not in body:
        return {}
    try:
        root = ET.fromstring(body.strip())
    except ET.ParseError:
        return {}
    result: Dict[str, str] = {}
    for child in root:
        tag = child.tag.split("}", 1)[-1]
        text = (child.text or "").strip()
        if tag in ("Code", "Message", "RequestId", "HostId") and text:
            result[tag] = text
    return result


def _safe_extract_tar(archive_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with tarfile.open(archive_path, "r:*") as tf:
        for member in tf.getmembers():
            member_path = (dest_dir / member.name).resolve()
            if (
                not str(member_path).startswith(str(dest_resolved) + os.sep)
                and member_path != dest_resolved
            ):
                raise ModelEdgeError(
                    E_DOWNLOAD_FAILED,
                    "Unsafe path detected in archive: {0}".format(member.name),
                )
        tf.extractall(dest_dir)


def _safe_extract_zip(archive_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            member_path = (dest_dir / info.filename).resolve()
            if (
                not str(member_path).startswith(str(dest_resolved) + os.sep)
                and member_path != dest_resolved
            ):
                raise ModelEdgeError(
                    E_DOWNLOAD_FAILED,
                    "Unsafe path detected in zip archive: {0}".format(info.filename),
                )
        zf.extractall(dest_dir)


def _safe_extract_archive(archive_path: Path, dest_dir: Path) -> None:
    if zipfile.is_zipfile(archive_path):
        _safe_extract_zip(archive_path, dest_dir)
        return
    if tarfile.is_tarfile(archive_path):
        _safe_extract_tar(archive_path, dest_dir)
        return
    raise ModelEdgeError(
        E_DOWNLOAD_FAILED,
        "Unsupported or corrupted asset archive format: {0}".format(archive_path.name),
    )


def _verify_downloaded_sha(file_path: Path, expected_raw: Optional[str], label: str) -> None:
    expected = strip_sha256_prefix(expected_raw or "")
    if not expected:
        return
    actual = sha256_file(file_path)
    if actual != expected:
        raise ModelEdgeError(
            E_CHECKSUM,
            "Downloaded {0} sha256 mismatch: expected {1}, got {2}".format(label, expected, actual),
        )


def _read_error_body(resp: Any, max_bytes: int = 8192) -> str:
    try:
        text = getattr(resp, "text", None)
        if isinstance(text, str) and text:
            return text[:max_bytes]
    except Exception:
        pass
    try:
        chunks = []
        total = 0
        for chunk in resp.iter_content(chunk_size=2048):
            if not chunk:
                continue
            chunks.append(chunk)
            total += len(chunk)
            if total >= max_bytes:
                break
        if chunks:
            return b"".join(chunks).decode("utf-8", errors="replace")[:max_bytes]
    except Exception:
        pass
    return ""


def _cleanup_cache_dir_if_empty(cache_dir: Path) -> None:
    """Remove cache_dir if it contains no files (avoids leaving empty .download directories)."""
    if not cache_dir.is_dir():
        return
    has_files = False
    for _, _, files in os.walk(cache_dir):
        if files:
            has_files = True
            break
    if not has_files:
        shutil.rmtree(cache_dir, ignore_errors=True)


def download_presigned_file(
    url: str,
    dest_file: Path,
    timeout: float = 60.0,
    verify: Any = True,
    session: Optional[requests.Session] = None,
    label: str = "file",
    now_fn: Optional[Callable[[], float]] = None,
) -> Path:
    """Download a file from a presigned URL with HTTP Range resume (never attaches AK/SK).

    Performs pre-flight URL TTL checks, parses OBS XML errors (Code/Message/RequestId) with
    accurate HTTP status codes, and validates Content-Length/Content-Range and single-part ETag MD5.
    """
    now = (now_fn or time.time)()
    expires_ts = parse_presigned_url_expires(url)
    if expires_ts is not None and now >= expires_ts:
        exp_utc = _format_utc_ts(expires_ts)
        raise ModelEdgeError(
            E_DOWNLOAD_FAILED,
            "Presigned URL for {0} expired at {1}; cannot download or resume.".format(
                label, exp_utc
            ),
            http_status=403,
            details={"artifact": label, "url_expired": True, "expires_at": exp_utc},
        )

    dest_file.parent.mkdir(parents=True, exist_ok=True)
    part_file = dest_file.with_suffix(dest_file.suffix + ".part")
    existing_size = part_file.stat().st_size if part_file.is_file() else 0

    headers: Dict[str, str] = {}
    if existing_size > 0:
        headers["Range"] = "bytes={0}-".format(existing_size)

    sess = session or requests.Session()
    try:
        with sess.get(url, headers=headers, stream=True, timeout=timeout, verify=verify) as resp:
            status = int(resp.status_code)
            resp_headers = getattr(resp, "headers", None) or {}
            if status == 416 and existing_size > 0:
                etag = _get_header_ci(resp_headers, "ETag")
                _verify_file_etag(part_file, etag, label)
                os.replace(part_file, dest_file)
                return dest_file

            if status not in (200, 206):
                body = _read_error_body(resp)
                obs_err = _parse_obs_xml_error(body)
                obs_code = obs_err.get("Code", "")
                obs_msg = obs_err.get("Message", "")
                req_id = obs_err.get("RequestId", "")
                now_after = (now_fn or time.time)()
                url_expired = status == 403 and (
                    (expires_ts is not None and now_after >= expires_ts)
                    or "expired" in obs_code.lower()
                    or "expired" in obs_msg.lower()
                )
                details: Dict[str, Any] = {"artifact": label, "http_status": status}
                if obs_code:
                    details["obs_code"] = obs_code
                if obs_msg:
                    details["obs_message"] = obs_msg
                if req_id:
                    details["request_id"] = req_id
                if expires_ts is not None:
                    details["url_expires_at"] = _format_utc_ts(expires_ts)
                if url_expired:
                    details["url_expired"] = True

                parts = ["Presigned download for {0} failed with HTTP {1}".format(label, status)]
                if obs_code:
                    parts.append("OBS Code={0}".format(obs_code))
                if obs_msg:
                    parts.append("Message={0}".format(obs_msg))
                if req_id:
                    parts.append("RequestId={0}".format(req_id))
                if url_expired:
                    exp_hint = _format_utc_ts(expires_ts) if expires_ts is not None else "unknown"
                    parts.append("presigned URL expired (Expires={0})".format(exp_hint))
                raise ModelEdgeError(
                    E_DOWNLOAD_FAILED,
                    "; ".join(parts),
                    http_status=status,
                    details=details,
                )

            mode = "ab" if status == 206 and existing_size > 0 else "wb"
            bytes_written = 0
            with open(part_file, mode) as f:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
                        bytes_written += len(chunk)

            # Integrity check: Content-Length / Content-Range size check
            content_len_raw = _get_header_ci(resp_headers, "Content-Length")
            if content_len_raw is not None:
                try:
                    expected_chunk_len = int(content_len_raw)
                except ValueError:
                    expected_chunk_len = None
                if expected_chunk_len is not None and bytes_written != expected_chunk_len:
                    raise ModelEdgeError(
                        E_DOWNLOAD_FAILED,
                        "Downloaded {0} truncated: expected {1} bytes, received {2} bytes".format(
                            label, expected_chunk_len, bytes_written
                        ),
                        http_status=status,
                        details={
                            "artifact": label,
                            "expected_bytes": expected_chunk_len,
                            "received_bytes": bytes_written,
                        },
                    )

            if status == 206:
                total_len = _parse_content_range_total(
                    _get_header_ci(resp_headers, "Content-Range")
                )
                if total_len is not None:
                    actual_total = part_file.stat().st_size
                    if actual_total != total_len:
                        raise ModelEdgeError(
                            E_DOWNLOAD_FAILED,
                            "Resumed {0} size mismatch: expected {1} bytes, got {2} bytes".format(
                                label, total_len, actual_total
                            ),
                            http_status=status,
                            details={
                                "artifact": label,
                                "expected_bytes": total_len,
                                "actual_bytes": actual_total,
                            },
                        )

            # Integrity check: single-part ETag MD5 verification
            etag = _get_header_ci(resp_headers, "ETag")
            try:
                _verify_file_etag(part_file, etag, label)
            except ModelEdgeError:
                try:
                    part_file.unlink()
                except OSError:
                    pass
                raise
    except requests.RequestException as e:
        raise ModelEdgeError(
            E_DOWNLOAD_FAILED,
            "Presigned download error for {0}: {1}".format(label, e),
            details={"artifact": label},
        )
    finally:
        if session is None:
            sess.close()

    os.replace(part_file, dest_file)
    return dest_file


class ModelPackageDownloader:
    """Requests device-bound offline model materials from pilot-manager and assembles the package."""

    def __init__(
        self,
        http_client: Optional[Any] = None,
        endpoint: Optional[str] = None,
        presigned_session: Optional[requests.Session] = None,
        now_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        if http_client is None:
            from cloudrobo_core.sdk import Config, HttpClient  # lazy import (D2)

            cfg = Config()
            http_client = HttpClient(cfg)
        self.http = http_client
        self._endpoint = endpoint
        self._presigned_session = presigned_session
        self._now_fn = now_fn or time.time

    def _resolve_base_url(self) -> str:
        if self._endpoint:
            return self._endpoint.rstrip("/")
        cfg = getattr(self.http, "config", None)
        if cfg is not None:
            ep = cfg.get_endpoint("pilot-manager") or cfg.get_endpoint(DEFAULT_SERVICE_KEY)
            if ep:
                return ep.rstrip("/")
        raise ModelEdgeError(
            E_DOWNLOAD_FAILED,
            "pilot-manager endpoint is not configured (set CLOUDROBO_ENDPOINT_PILOT_MANAGER or --endpoint)",
        )

    def _resolve_verify(self) -> Any:
        cfg = getattr(self.http, "config", None)
        if cfg is None:
            return True
        if getattr(cfg, "ca_bundle", ""):
            return cfg.ca_bundle
        return getattr(cfg, "verify_ssl", True)

    def _map_api_error(
        self,
        exc: Exception,
        action_desc: str,
        stale_cache_expired: bool = False,
    ) -> ModelEdgeError:
        status_code = getattr(exc, "status_code", None)
        err_text = str(exc)
        exc_name = type(exc).__name__

        if (
            status_code == 409
            or exc_name == "ResourceConflictError"
            or "(409)" in err_text
            or "already issued" in err_text.lower()
        ):
            hint = ""
            if stale_cache_expired:
                hint = " (Cached presigned URLs expired and cannot be reused; contact ops/business if re-issue via revoke is authorized.)"
            return ModelEdgeError(
                E_ALREADY_ISSUED,
                "Conflict (409) during {0}: {1}{2}".format(action_desc, err_text, hint),
                http_status=409,
                details={"server_error": err_text, "stale_cache_expired": stale_cache_expired},
            )

        if status_code == 403 or "PERMISSION_DENIED" in err_text or "(403)" in err_text:
            return ModelEdgeError(
                E_PERMISSION_DENIED,
                "Permission denied (403): ensure IAM AK/SK is granted action '{0}'. Detail: {1}".format(
                    REQUIRED_IAM_ACTION, err_text
                ),
                http_status=403,
                details={"server_error": err_text},
            )

        if status_code == 404 or exc_name == "ResourceNotFoundError" or "(404)" in err_text:
            return ModelEdgeError(
                E_MODEL_NOT_FOUND,
                "Resource not found (404) during {0}: {1}".format(action_desc, err_text),
                http_status=404,
                details={"server_error": err_text},
            )

        if status_code is None:
            if exc_name == "AuthenticationError":
                status_code = 401
            elif exc_name == "RateLimitError":
                status_code = 429

        return ModelEdgeError(
            E_DOWNLOAD_FAILED,
            "Failed to {0}: {1}".format(action_desc, err_text),
            http_status=int(status_code) if isinstance(status_code, int) else 500,
            details={"server_error": err_text},
        )

    def download(
        self,
        robot_id: str,
        asset_id: str,
        version_id: str,
        device_id: str,
        robot_sn: str,
        output_dir: Path,
        idempotency_key: Optional[str] = None,
    ) -> DownloadResult:
        target_dir = Path(output_dir).resolve()
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        verify = self._resolve_verify()

        download_cache_dir = target_dir.parent / ".{0}.download".format(target_dir.name)
        idem_key = idempotency_key or str(uuid.uuid4())
        base_url = self._resolve_base_url()
        issue_url = "{0}/v1/robots/{1}/model-packages".format(base_url, robot_id)
        payload = {
            "asset_id": asset_id,
            "version_id": version_id,
            "device_id": device_id,
            "robot_sn": robot_sn,
        }
        headers = {"Idempotency-Key": idem_key}

        try:
            resp = self.http.post(issue_url, json=payload, headers=headers)
        except Exception as e:
            _cleanup_cache_dir_if_empty(download_cache_dir)
            raise self._map_api_error(e, "request model package materials")

        if not isinstance(resp, dict):
            _cleanup_cache_dir_if_empty(download_cache_dir)
            raise ModelEdgeError(E_DOWNLOAD_FAILED, "Unexpected response from pilot-manager")

        asset_url = resp.get("asset_download_url")
        so_url = resp.get("so_download_url")
        wbbin_url = resp.get("wbbin_download_url")
        checksum_obj = resp.get("checksum") or {}

        if not asset_url or not so_url or not wbbin_url:
            _cleanup_cache_dir_if_empty(download_cache_dir)
            raise ModelEdgeError(
                E_DOWNLOAD_FAILED,
                "Response missing required download URLs (asset_download_url, so_download_url, wbbin_download_url)",
            )

        archive_name = (
            "package.zip" if ".zip" in str(asset_url).split("?")[0].lower() else "package.tar.gz"
        )
        archive_path = download_cache_dir / archive_name

        try:
            if not archive_path.is_file():
                download_presigned_file(
                    str(asset_url),
                    archive_path,
                    verify=verify,
                    session=self._presigned_session,
                    label="asset package",
                    now_fn=self._now_fn,
                )

            cached_runtime_so = download_cache_dir / "liblicense_runtime.so"
            if not cached_runtime_so.is_file():
                download_presigned_file(
                    str(so_url),
                    cached_runtime_so,
                    verify=verify,
                    session=self._presigned_session,
                    label="liblicense_runtime.so",
                    now_fn=self._now_fn,
                )

            cached_wb_bin = download_cache_dir / "device_whitebox.bin"
            expected_bin_sha = strip_sha256_prefix(str(checksum_obj.get("bin") or ""))
            bin_already_valid = (
                cached_wb_bin.is_file()
                and expected_bin_sha
                and sha256_file(cached_wb_bin) == expected_bin_sha
            )
            if not bin_already_valid:
                download_presigned_file(
                    str(wbbin_url),
                    cached_wb_bin,
                    verify=verify,
                    session=self._presigned_session,
                    label="device_whitebox.bin",
                    now_fn=self._now_fn,
                )
            _verify_downloaded_sha(cached_wb_bin, checksum_obj.get("bin"), "device_whitebox.bin")
        except Exception:
            _cleanup_cache_dir_if_empty(download_cache_dir)
            raise

        pid = os.getpid()
        staging_dir = target_dir.parent / ".{0}.staging.{1}".format(target_dir.name, pid)
        backup_dir = target_dir.parent / ".{0}.bak.{1}".format(target_dir.name, pid)
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=True)

        try:
            _safe_extract_archive(archive_path, staging_dir)

            lib_dir = staging_dir / "lib"
            lib_dir.mkdir(parents=True, exist_ok=True)

            so_dest = lib_dir / "liblicense_runtime.so"
            shutil.copy2(cached_runtime_so, so_dest)
            try:
                os.chmod(so_dest, 0o700)
            except OSError:
                pass

            bin_dest = lib_dir / "device_whitebox.bin"
            shutil.copy2(cached_wb_bin, bin_dest)
            try:
                os.chmod(bin_dest, 0o600)
            except OSError:
                pass

            wrap_to_persist = {k: v for k, v in resp.items() if k not in _TRANSIENT_WRAP_FIELDS}
            wrap_to_persist["robot_id"] = robot_id
            wrap_to_persist["robot_sn"] = robot_sn
            wrap_to_persist["device_id"] = device_id
            wrap_to_persist["asset_id"] = asset_id
            wrap_to_persist["version_id"] = version_id

            sec_dir = staging_dir / "security"
            sec_dir.mkdir(parents=True, exist_ok=True)
            wrap_path = sec_dir / "model_key_wrap.json"
            with open(wrap_path, "w", encoding="utf-8") as f:
                json.dump(wrap_to_persist, f, indent=2, ensure_ascii=False)
                f.write("\n")
            try:
                os.chmod(wrap_path, 0o600)
            except OSError:
                pass

            generate_checksums_v2(staging_dir)

            if target_dir.exists():
                if backup_dir.exists():
                    shutil.rmtree(backup_dir, ignore_errors=True)
                os.replace(target_dir, backup_dir)
            os.replace(staging_dir, target_dir)
            if backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
            shutil.rmtree(download_cache_dir, ignore_errors=True)
        except Exception as e:
            shutil.rmtree(staging_dir, ignore_errors=True)
            if not target_dir.exists() and backup_dir.exists():
                try:
                    os.replace(backup_dir, target_dir)
                except OSError:
                    pass
            _cleanup_cache_dir_if_empty(download_cache_dir)
            if isinstance(e, ModelEdgeError):
                raise
            raise ModelEdgeError(
                E_DOWNLOAD_FAILED,
                "Failed to assemble downloaded model package: {0}".format(e),
            )

        return DownloadResult(
            robot_id=robot_id,
            asset_id=asset_id,
            version_id=version_id,
            output_dir=target_dir,
            checksum_file=target_dir / "CHECKSUMS.json",
            idempotency_key=idem_key,
        )
