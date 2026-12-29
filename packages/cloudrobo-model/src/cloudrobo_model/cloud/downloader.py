"""Cloud offline model package downloader (`cloudrobo model-package download` & `revoke`).

Uses existing hw-cloudrobo-core HttpClient (AK/SK APIG signing, env > config precedence,
existing SSL settings) for the single material-issue POST with Idempotency-Key, caches
the issued response in the hidden download cache directory so retries within the
presigned URL TTL do not re-POST and burn robot_sn, downloads the asset directory via
OBS SDK (or legacy presigned archive URL), downloads liblicense_runtime.so and
device_whitebox.bin via presigned URLs without carrying AK/SK, validates integrity
(Content-Length/Content-Range, opaque ETag resume consistency, SHA-256 checksums), and
atomically commits.
"""

from __future__ import annotations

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
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, List, Optional, Tuple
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
ISSUE_CACHE_FILENAME = "issue_response.json"
OBS_ETAG_CACHE_FILENAME = "obs_etags.json"
PRESIGNED_TTL_BUFFER_SECONDS = 30

_SHA256_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+)$", re.IGNORECASE)
_REGION_HOST_RE = re.compile(r"^[^.]+\.([a-z]{2}-[a-z]+-\d+)\.", re.IGNORECASE)
_REGION_TOKEN_RE = re.compile(r"^[a-z0-9-]+$", re.IGNORECASE)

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


@dataclass
class RevokeResult:
    robot_id: str
    asset_id: str
    version_id: str
    device_id: str
    issue_id: str
    status: str
    raw: Dict[str, Any]


def _normalize_etag(etag: Optional[str]) -> Optional[str]:
    """Normalize HTTP/OBS ETag as an opaque entity tag token without weak hashing."""
    if not etag:
        return None
    clean = str(etag).strip()
    if clean.startswith(("W/", "w/")):
        clean = clean[2:].strip()
    clean = clean.strip('"').strip("'")
    return clean or None


def _extract_sha256_digest(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    candidate = strip_sha256_prefix(str(raw).strip().strip('"').strip("'"))
    if _SHA256_HEX64_RE.match(candidate):
        return candidate
    return None


def _verify_sha256_metadata(file_path: Path, expected_raw: Optional[str], label: str) -> None:
    expected_sha = _extract_sha256_digest(expected_raw)
    if not expected_sha:
        return
    actual_sha = sha256_file(file_path)
    if actual_sha != expected_sha:
        raise ModelEdgeError(
            E_CHECKSUM,
            "Downloaded {0} SHA-256 mismatch: expected {1}, got {2}".format(
                label, expected_sha, actual_sha
            ),
            http_status=422,
            details={
                "artifact": label,
                "expected_sha256": expected_sha,
                "actual_sha256": actual_sha,
            },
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
        except (ValueError, TypeError) as exc:
            logger.debug("Invalid Expires query parameter in presigned URL: %s", exc)

    amz_date_vals = qs.get("x-amz-date")
    amz_exp_vals = qs.get("x-amz-expires")
    if amz_date_vals and amz_exp_vals:
        try:
            dt = datetime.strptime(amz_date_vals[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            return int(dt.timestamp()) + int(amz_exp_vals[0])
        except (ValueError, TypeError) as exc:
            logger.debug("Invalid X-Amz-Date/Expires parameters in presigned URL: %s", exc)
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


def _is_obs_url(url: str) -> bool:
    return str(url or "").strip().lower().startswith("obs://")


def parse_obs_url(obs_url: str) -> Tuple[str, str]:
    """Parse obs://bucket/prefix into (bucket_name, obs_prefix)."""
    raw = str(obs_url or "").strip()
    if not raw.lower().startswith("obs://"):
        raise ModelEdgeError(
            E_DOWNLOAD_FAILED,
            "Invalid OBS URL: {0}".format(obs_url),
            http_status=400,
        )
    without_scheme = raw[6:]
    parts = without_scheme.split("/", 1)
    bucket = parts[0].strip()
    prefix = parts[1].lstrip("/") if len(parts) > 1 else ""
    if not bucket:
        raise ModelEdgeError(
            E_DOWNLOAD_FAILED,
            "OBS URL missing bucket name: {0}".format(obs_url),
            http_status=400,
        )
    return bucket, prefix


def _extract_region_from_endpoint(
    endpoint: Optional[str], cfg: Optional[Any] = None
) -> Optional[str]:
    if not endpoint:
        return None
    try:
        host = (urlparse(endpoint).hostname or "").lower()
    except Exception:
        return None
    if not host:
        return None

    endpoints_map = getattr(cfg, "endpoints", None) if cfg is not None else None
    if isinstance(endpoints_map, dict):
        for tpl in endpoints_map.values():
            if not isinstance(tpl, str) or "{region}" not in tpl:
                continue
            tpl_host = (urlparse(tpl).hostname or "").lower()
            marker = ".{region}."
            if marker in tpl_host:
                _, suffix = tpl_host.split(marker, 1)
                dot_suffix = "." + suffix
                if host.endswith(dot_suffix):
                    prefix_part = host[: -len(dot_suffix)]
                    candidate = prefix_part.rsplit(".", 1)[-1]
                    if candidate and _REGION_TOKEN_RE.match(candidate):
                        return candidate

    m = _REGION_HOST_RE.match(host)
    return m.group(1) if m else None


def _extract_obs_endpoint_from_presigned_url(url: Optional[str]) -> Optional[str]:
    """Infer OBS service endpoint (scheme://obs.<domain>[:port]) from a presigned OBS URL."""
    if not url:
        return None
    try:
        parsed = urlparse(str(url).strip())
        host = (parsed.hostname or "").lower()
    except Exception:
        return None
    if parsed.scheme not in ("http", "https") or not host:
        return None
    if ".obs." in host:
        obs_host = "obs." + host.split(".obs.", 1)[1]
    elif host.startswith("obs.") and host.count(".") >= 3:
        obs_host = host
    else:
        return None
    port = ":{0}".format(parsed.port) if parsed.port else ""
    return "{0}://{1}{2}".format(parsed.scheme, obs_host, port)


def _safe_extract_tar(archive_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    safe_members: List[tarfile.TarInfo] = []
    with tarfile.open(archive_path, "r:*") as tf:
        for member in tf.getmembers():
            if (
                member.issym()
                or member.islnk()
                or member.ischr()
                or member.isblk()
                or member.isfifo()
                or not (member.isreg() or member.isdir())
            ):
                raise ModelEdgeError(
                    E_DOWNLOAD_FAILED,
                    "Unsafe member type detected in archive: {0}".format(member.name),
                )

            member_name = member.name
            member_name_posix = member_name.replace("\\", "/")
            member_posix_path = PurePosixPath(member_name_posix)
            if (
                not member_name
                or "\x00" in member_name
                or member_name_posix.startswith("/")
                or os.path.isabs(member_name)
                or member_posix_path.is_absolute()
                or ".." in member_posix_path.parts
                or ".." in Path(member_name).parts
            ):
                raise ModelEdgeError(
                    E_DOWNLOAD_FAILED,
                    "Unsafe path detected in archive: {0}".format(member.name),
                )

            member_path = (dest_resolved / member_name_posix).resolve()
            try:
                in_dest = (
                    os.path.commonpath([str(dest_resolved), str(member_path)])
                    == str(dest_resolved)
                )
            except ValueError:
                in_dest = False
            if not in_dest:
                raise ModelEdgeError(
                    E_DOWNLOAD_FAILED,
                    "Unsafe path detected in archive: {0}".format(member.name),
                )
            safe_members.append(member)

        tf.extractall(dest_dir, members=safe_members)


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


def _archive_contains_manifest(archive_path: Path) -> bool:
    try:
        if zipfile.is_zipfile(archive_path):
            with zipfile.ZipFile(archive_path, "r") as zf:
                return any(
                    Path(name).as_posix().lstrip("./") == "manifest.json" for name in zf.namelist()
                )
        if tarfile.is_tarfile(archive_path):
            with tarfile.open(archive_path, "r:*") as tf:
                return any(
                    Path(m.name).as_posix().lstrip("./") == "manifest.json" for m in tf.getmembers()
                )
    except Exception:
        return False
    return False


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
    except (AttributeError, OSError, ValueError) as exc:
        logger.debug("Failed to read response text property: %s", exc)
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
    except (AttributeError, OSError, ValueError) as exc:
        logger.debug("Failed to stream response error body: %s", exc)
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
    accurate HTTP status codes, and validates Content-Length/Content-Range, resume ETag
    consistency, and SHA-256 response headers when present.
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
    etag_sidecar = dest_file.with_suffix(dest_file.suffix + ".part.etag")
    existing_size = part_file.stat().st_size if part_file.is_file() else 0
    recorded_etag: Optional[str] = None
    if existing_size > 0 and etag_sidecar.is_file():
        try:
            recorded_etag = _normalize_etag(etag_sidecar.read_text(encoding="utf-8"))
        except OSError as exc:
            logger.debug("Failed to read partial ETag sidecar %s: %s", etag_sidecar, exc)

    headers: Dict[str, str] = {}
    if existing_size > 0:
        headers["Range"] = "bytes={0}-".format(existing_size)

    def _extract_resp_sha256(hdrs: Any) -> Optional[str]:
        for hdr_name in ("x-obs-meta-sha256", "x-amz-meta-sha256", "x-amz-content-sha256"):
            val = _get_header_ci(hdrs, hdr_name)
            digest = _extract_sha256_digest(val)
            if digest:
                return digest
        return None

    def _remove_part_files() -> None:
        for path in (part_file, etag_sidecar):
            try:
                if path.exists():
                    path.unlink()
            except OSError as exc:
                logger.debug("Failed to remove temporary file %s: %s", path, exc)

    sess = session or requests.Session()
    try:
        with sess.get(url, headers=headers, stream=True, timeout=timeout, verify=verify) as resp:
            status = int(resp.status_code)
            resp_headers = getattr(resp, "headers", None) or {}
            resp_etag = _normalize_etag(_get_header_ci(resp_headers, "ETag"))
            if status == 416 and existing_size > 0:
                if recorded_etag and resp_etag and recorded_etag != resp_etag:
                    _remove_part_files()
                    raise ModelEdgeError(
                        E_CHECKSUM,
                        "Resumed {0} ETag changed during download: expected {1}, got {2}".format(
                            label, recorded_etag, resp_etag
                        ),
                        http_status=422,
                        details={
                            "artifact": label,
                            "expected_etag": recorded_etag,
                            "actual_etag": resp_etag,
                        },
                    )
                _verify_sha256_metadata(part_file, _extract_resp_sha256(resp_headers), label)
                os.replace(part_file, dest_file)
                try:
                    if etag_sidecar.exists():
                        etag_sidecar.unlink()
                except OSError as exc:
                    logger.debug("Failed to remove ETag sidecar %s: %s", etag_sidecar, exc)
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

            if status == 206 and existing_size > 0 and recorded_etag and resp_etag:
                if recorded_etag != resp_etag:
                    _remove_part_files()
                    raise ModelEdgeError(
                        E_CHECKSUM,
                        "Resumed {0} ETag changed during download: expected {1}, got {2}".format(
                            label, recorded_etag, resp_etag
                        ),
                        http_status=422,
                        details={
                            "artifact": label,
                            "expected_etag": recorded_etag,
                            "actual_etag": resp_etag,
                        },
                    )

            mode = "ab" if status == 206 and existing_size > 0 else "wb"
            bytes_written = 0
            with open(part_file, mode) as f:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
                        bytes_written += len(chunk)

            if resp_etag:
                try:
                    etag_sidecar.write_text(resp_etag, encoding="utf-8")
                except OSError as exc:
                    logger.debug("Failed to persist partial ETag sidecar %s: %s", etag_sidecar, exc)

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

            # Integrity check: SHA-256 response header verification when provided
            try:
                _verify_sha256_metadata(part_file, _extract_resp_sha256(resp_headers), label)
            except ModelEdgeError:
                _remove_part_files()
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
    try:
        if etag_sidecar.exists():
            etag_sidecar.unlink()
    except OSError as exc:
        logger.debug("Failed to remove ETag sidecar %s: %s", etag_sidecar, exc)
    return dest_file


class ModelPackageDownloader:
    """Requests device-bound offline model materials from pilot-manager and assembles the package."""

    def __init__(
        self,
        http_client: Optional[Any] = None,
        endpoint: Optional[str] = None,
        presigned_session: Optional[requests.Session] = None,
        obs_client: Optional[Any] = None,
        obs_endpoint: Optional[str] = None,
        now_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        if http_client is None:
            from cloudrobo_core.sdk import Config, HttpClient  # lazy import (D2)

            cfg = Config()
            http_client = HttpClient(cfg)
        self.http = http_client
        self._endpoint = endpoint
        self._presigned_session = presigned_session
        self._obs_client = obs_client
        self._obs_endpoint = obs_endpoint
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

    def _get_obs_client(
        self,
        bucket_name: str,
        presigned_urls: Tuple[Optional[str], ...] = (),
    ) -> Tuple[Any, bool]:
        """Return (obs_client, should_close) for downloading obs:// asset directories."""
        if self._obs_client is not None:
            return self._obs_client, False

        from cloudrobo_core.sdk.obs_client import OBSClient  # lazy import

        cfg = getattr(self.http, "config", None)
        endpoints_map = getattr(cfg, "endpoints", None) if cfg is not None else None
        obs_tpl = (
            endpoints_map.get("cloudrobo-obs", "").strip()
            if isinstance(endpoints_map, dict)
            and isinstance(endpoints_map.get("cloudrobo-obs"), str)
            else ""
        )
        api_ep = self._endpoint or os.environ.get("CLOUDROBO_ENDPOINT_PILOT_MANAGER", "").strip()
        inferred_region = _extract_region_from_endpoint(api_ep, cfg) if api_ep else None
        cfg_region = getattr(cfg, "region", "") if cfg is not None else ""
        target_region = inferred_region or (cfg_region if isinstance(cfg_region, str) else "")

        override_ep = (
            (self._obs_endpoint or "").strip()
            or os.environ.get("CLOUDROBO_OBS_ENDPOINT", "").strip()
            or os.environ.get("CLOUDROBO_ENDPOINT_CLOUDROBO_OBS", "").strip()
        )
        if not override_ep and obs_tpl and "{region}" not in obs_tpl:
            override_ep = obs_tpl
        if not override_ep:
            for purl in presigned_urls:
                inferred_ep = _extract_obs_endpoint_from_presigned_url(purl)
                if not inferred_ep:
                    continue
                ep_region = _extract_region_from_endpoint(inferred_ep)
                if not target_region or not ep_region or ep_region == target_region:
                    override_ep = inferred_ep
                    break
        if not override_ep and inferred_region and obs_tpl and "{region}" in obs_tpl:
            override_ep = obs_tpl.replace("{region}", inferred_region)

        if override_ep:
            return OBSClient(cfg, bucket_name=bucket_name, endpoint=override_ep), True
        return OBSClient(cfg, bucket_name=bucket_name), True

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

    def _issue_cache_identity(
        self,
        robot_id: str,
        asset_id: str,
        version_id: str,
        device_id: str,
        robot_sn: str,
    ) -> Dict[str, str]:
        return {
            "robot_id": robot_id,
            "asset_id": asset_id,
            "version_id": version_id,
            "device_id": device_id,
            "robot_sn": robot_sn,
        }

    def _load_cached_issue(
        self,
        cache_dir: Path,
        robot_id: str,
        asset_id: str,
        version_id: str,
        device_id: str,
        robot_sn: str,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str], bool]:
        """Load reusable issue_response.json if identity matches and presigned URLs are unexpired.

        Returns (response_dict, idempotency_key, stale_cache_expired).
        """
        cache_file = cache_dir / ISSUE_CACHE_FILENAME
        if not cache_file.is_file():
            return None, None, False
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None, None, False

        expected_id = self._issue_cache_identity(
            robot_id, asset_id, version_id, device_id, robot_sn
        )
        if not isinstance(cached, dict) or cached.get("identity") != expected_id:
            return None, None, False

        resp = cached.get("response")
        if not isinstance(resp, dict):
            return None, None, False

        now = self._now_fn()
        for url_key in ("asset_download_url", "so_download_url", "wbbin_download_url"):
            url = resp.get(url_key)
            if not url or _is_obs_url(str(url)):
                continue
            exp = parse_presigned_url_expires(str(url))
            if exp is not None and now + PRESIGNED_TTL_BUFFER_SECONDS >= exp:
                logger.warning(
                    "Cached issue response presigned URL (%s) expired at %s; clearing stale cache",
                    url_key,
                    _format_utc_ts(exp),
                )
                try:
                    cache_file.unlink()
                except OSError as exc:
                    logger.debug("Failed to remove expired issue cache %s: %s", cache_file, exc)
                return None, None, True

        logger.info("Reusing cached issue response from %s (avoiding duplicate POST)", cache_file)
        return resp, str(cached.get("idempotency_key") or ""), False

    def _save_cached_issue(
        self,
        cache_dir: Path,
        robot_id: str,
        asset_id: str,
        version_id: str,
        device_id: str,
        robot_sn: str,
        idem_key: str,
        resp: Dict[str, Any],
    ) -> Path:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / ISSUE_CACHE_FILENAME
        tmp_file = cache_dir / (ISSUE_CACHE_FILENAME + ".tmp")
        payload = {
            "identity": self._issue_cache_identity(
                robot_id, asset_id, version_id, device_id, robot_sn
            ),
            "idempotency_key": idem_key,
            "cached_at": int(self._now_fn()),
            "response": resp,
        }
        tmp_file.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        try:
            os.chmod(tmp_file, 0o600)
        except OSError as exc:
            logger.debug("Failed to chmod 0600 on %s: %s", tmp_file, exc)
        os.replace(tmp_file, cache_file)
        return cache_file

    def _download_obs_asset_dir(
        self,
        obs_url: str,
        dest_dir: Path,
        presigned_urls: Tuple[Optional[str], ...] = (),
    ) -> Path:
        bucket, prefix = parse_obs_url(obs_url)
        obs_client, should_close = self._get_obs_client(bucket, presigned_urls=presigned_urls)
        try:
            objects = obs_client.list_objects(prefix=prefix, max_keys=1000, bucket_name=bucket)
            list_err = getattr(obs_client, "last_list_error", None)
            if list_err:
                status = list_err.get("status")
                raise ModelEdgeError(
                    E_DOWNLOAD_FAILED,
                    "Failed to list OBS asset directory {0}: {1}".format(obs_url, list_err),
                    http_status=int(status) if isinstance(status, int) else 500,
                    details={
                        "artifact": "asset directory",
                        "obs_url": obs_url,
                        "obs_error": list_err,
                    },
                )

            if not objects:
                raise ModelEdgeError(
                    E_DOWNLOAD_FAILED,
                    "OBS asset directory is empty or not found: {0}".format(obs_url),
                    http_status=404,
                    details={"artifact": "asset directory", "obs_url": obs_url},
                )

            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_resolved = dest_dir.resolve()
            norm_prefix = prefix.rstrip("/") + "/" if prefix else ""
            downloaded_files = 0
            etag_cache_path = dest_dir.parent / OBS_ETAG_CACHE_FILENAME
            cached_etags: Dict[str, str] = {}
            if etag_cache_path.is_file():
                try:
                    loaded_etags = json.loads(etag_cache_path.read_text(encoding="utf-8"))
                    if isinstance(loaded_etags, dict):
                        cached_etags = {
                            str(k): str(v) for k, v in loaded_etags.items() if v is not None
                        }
                except (OSError, json.JSONDecodeError) as exc:
                    logger.debug("Ignoring unreadable OBS ETag cache %s: %s", etag_cache_path, exc)

            for obj in sorted(objects, key=lambda o: str(o.get("key", ""))):
                key = str(obj.get("key", ""))
                if not key:
                    continue
                if norm_prefix and key.startswith(norm_prefix):
                    rel_path = key[len(norm_prefix) :]
                elif prefix and key.startswith(prefix):
                    rel_path = key[len(prefix) :].lstrip("/")
                else:
                    rel_path = key.lstrip("/")

                if not rel_path:
                    continue

                rel_posix = rel_path.replace("\\", "/")
                rel_parts = Path(rel_posix).parts
                if rel_posix.startswith("/") or ".." in rel_parts:
                    raise ModelEdgeError(
                        E_DOWNLOAD_FAILED,
                        "Unsafe path detected in OBS asset directory: {0}".format(key),
                        http_status=400,
                        details={"artifact": "asset directory", "obs_key": key},
                    )

                local_target = (dest_dir / rel_posix).resolve()
                if (
                    not str(local_target).startswith(str(dest_resolved) + os.sep)
                    and local_target != dest_resolved
                ):
                    raise ModelEdgeError(
                        E_DOWNLOAD_FAILED,
                        "Unsafe target path detected for OBS object: {0}".format(key),
                        http_status=400,
                        details={"artifact": "asset directory", "obs_key": key},
                    )

                if key.endswith("/"):
                    local_target.mkdir(parents=True, exist_ok=True)
                    continue

                expected_size = obj.get("size")
                if expected_size is not None:
                    try:
                        expected_size = int(expected_size)
                    except (ValueError, TypeError):
                        expected_size = None
                norm_etag = _normalize_etag(obj.get("etag"))
                expected_sha256 = _extract_sha256_digest(obj.get("sha256"))

                already_valid = False
                if local_target.is_file() and (
                    expected_size is None or local_target.stat().st_size == expected_size
                ):
                    etag_ok = norm_etag is None or cached_etags.get(rel_posix) == norm_etag
                    sha_ok = expected_sha256 is None or sha256_file(local_target) == expected_sha256
                    if etag_ok and sha_ok:
                        already_valid = True

                if not already_valid:
                    local_target.parent.mkdir(parents=True, exist_ok=True)
                    ok = obs_client.download_file(
                        key,
                        str(local_target),
                        bucket_name=bucket,
                        enable_checkpoint=True,
                    )
                    if not ok:
                        dl_err = getattr(obs_client, "last_download_error", None)
                        status = dl_err.get("status") if isinstance(dl_err, dict) else None
                        raise ModelEdgeError(
                            E_DOWNLOAD_FAILED,
                            "Failed to download OBS asset '{0}' from {1}: {2}".format(
                                rel_posix, obs_url, dl_err or "download_file returned False"
                            ),
                            http_status=int(status) if isinstance(status, int) else 500,
                            details={
                                "artifact": "asset:{0}".format(rel_posix),
                                "obs_url": obs_url,
                                "obs_key": key,
                                "obs_error": dl_err,
                            },
                        )

                    if not local_target.is_file():
                        raise ModelEdgeError(
                            E_DOWNLOAD_FAILED,
                            "OBS asset '{0}' missing after download".format(rel_posix),
                            details={"artifact": "asset:{0}".format(rel_posix), "obs_key": key},
                        )

                    if expected_size is not None:
                        actual_size = local_target.stat().st_size
                        if actual_size != expected_size:
                            raise ModelEdgeError(
                                E_DOWNLOAD_FAILED,
                                "OBS asset '{0}' size mismatch: expected {1} bytes, got {2} bytes".format(
                                    rel_posix, expected_size, actual_size
                                ),
                                details={
                                    "artifact": "asset:{0}".format(rel_posix),
                                    "expected_bytes": expected_size,
                                    "actual_bytes": actual_size,
                                },
                            )

                    _verify_sha256_metadata(
                        local_target, expected_sha256, "OBS asset '{0}'".format(rel_posix)
                    )
                    if norm_etag:
                        cached_etags[rel_posix] = norm_etag
                        try:
                            etag_cache_path.write_text(
                                json.dumps(cached_etags, indent=2, ensure_ascii=False) + "\n",
                                encoding="utf-8",
                            )
                        except OSError as exc:
                            logger.debug(
                                "Failed to update OBS ETag cache %s: %s", etag_cache_path, exc
                            )

                downloaded_files += 1

            if downloaded_files == 0:
                raise ModelEdgeError(
                    E_DOWNLOAD_FAILED,
                    "OBS asset directory contains no downloadable files: {0}".format(obs_url),
                    http_status=404,
                    details={"artifact": "asset directory", "obs_url": obs_url},
                )
            return dest_dir
        finally:
            if should_close and hasattr(obs_client, "close"):
                try:
                    obs_client.close()
                except Exception as exc:
                    logger.debug("Ignored error while closing OBS client: %s", exc)

    @staticmethod
    def _populate_staging_from_asset_dir(asset_cache_dir: Path, staging_dir: Path) -> None:
        all_files = [p for p in asset_cache_dir.rglob("*") if p.is_file()]
        if (
            not (asset_cache_dir / "manifest.json").is_file()
            and len(all_files) == 1
            and _archive_contains_manifest(all_files[0])
        ):
            _safe_extract_archive(all_files[0], staging_dir)
            return

        for root, dirs, files in os.walk(asset_cache_dir):
            rel_root = Path(root).relative_to(asset_cache_dir)
            for dname in dirs:
                (staging_dir / rel_root / dname).mkdir(parents=True, exist_ok=True)
            for fname in files:
                src = Path(root) / fname
                dst = staging_dir / rel_root / fname
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

    def revoke(
        self,
        robot_id: str,
        asset_id: str,
        version_id: str,
        device_id: str,
        reason: str = "debug",
    ) -> RevokeResult:
        """Revoke an issued model package record (debug / authorized business re-issue only)."""
        base_url = self._resolve_base_url()
        revoke_url = "{0}/v1/robots/{1}/model-packages/revoke".format(base_url, robot_id)
        payload = {
            "asset_id": asset_id,
            "version_id": version_id,
            "device_id": device_id,
            "reason": reason,
        }
        try:
            resp = self.http.post(revoke_url, json=payload)
        except Exception as e:
            raise self._map_api_error(e, "revoke model package")

        if not isinstance(resp, dict):
            raise ModelEdgeError(
                E_DOWNLOAD_FAILED, "Unexpected response from pilot-manager revoke API"
            )

        return RevokeResult(
            robot_id=robot_id,
            asset_id=asset_id,
            version_id=version_id,
            device_id=device_id,
            issue_id=str(resp.get("issue_id", "")),
            status=str(resp.get("status", "")),
            raw=resp,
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

        # Keep resumable download cache outside target_dir so target_dir stays untouched until commit
        download_cache_dir = target_dir.parent / ".{0}.download".format(target_dir.name)

        cached_resp, cached_idem_key, stale_cache_expired = self._load_cached_issue(
            download_cache_dir,
            robot_id=robot_id,
            asset_id=asset_id,
            version_id=version_id,
            device_id=device_id,
            robot_sn=robot_sn,
        )

        if cached_resp is not None:
            resp = cached_resp
            idem_key = idempotency_key or cached_idem_key or str(uuid.uuid4())
        else:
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
                raise self._map_api_error(
                    e,
                    "request model package materials",
                    stale_cache_expired=stale_cache_expired,
                )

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

        # Persist issue response BEFORE downloading so retries within TTL never re-POST and burn robot_sn
        if cached_resp is None:
            self._save_cached_issue(
                download_cache_dir,
                robot_id=robot_id,
                asset_id=asset_id,
                version_id=version_id,
                device_id=device_id,
                robot_sn=robot_sn,
                idem_key=idem_key,
                resp=resp,
            )

        asset_is_obs = _is_obs_url(str(asset_url))
        asset_cache_dir = download_cache_dir / "asset"
        archive_name = (
            "package.zip" if ".zip" in str(asset_url).split("?")[0].lower() else "package.tar.gz"
        )
        archive_path = download_cache_dir / archive_name

        try:
            if asset_is_obs:
                self._download_obs_asset_dir(
                    str(asset_url),
                    asset_cache_dir,
                    presigned_urls=(str(so_url), str(wbbin_url)),
                )
            else:
                if not archive_path.is_file():
                    download_presigned_file(
                        str(asset_url),
                        archive_path,
                        verify=verify,
                        session=self._presigned_session,
                        label="asset package",
                        now_fn=self._now_fn,
                    )
                _verify_downloaded_sha(archive_path, checksum_obj.get("asset"), "asset package")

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
            _verify_downloaded_sha(
                cached_runtime_so, checksum_obj.get("so"), "liblicense_runtime.so"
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
            if asset_is_obs:
                self._populate_staging_from_asset_dir(asset_cache_dir, staging_dir)
            else:
                _safe_extract_archive(archive_path, staging_dir)

            lib_dir = staging_dir / "lib"
            lib_dir.mkdir(parents=True, exist_ok=True)

            so_dest = lib_dir / "liblicense_runtime.so"
            shutil.copy2(cached_runtime_so, so_dest)
            try:
                os.chmod(so_dest, 0o700)
            except OSError as exc:
                logger.debug("Failed to chmod 0700 on %s: %s", so_dest, exc)

            bin_dest = lib_dir / "device_whitebox.bin"
            shutil.copy2(cached_wb_bin, bin_dest)
            try:
                os.chmod(bin_dest, 0o600)
            except OSError as exc:
                logger.debug("Failed to chmod 0600 on %s: %s", bin_dest, exc)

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
            except OSError as exc:
                logger.debug("Failed to chmod 0600 on %s: %s", wrap_path, exc)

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
                except OSError as restore_exc:
                    logger.debug("Failed to restore backup dir %s: %s", backup_dir, restore_exc)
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
