"""Standard error codes and exceptions for offline model package validation and download."""

from __future__ import annotations

from typing import Any, Dict, Optional

# --- Package Validation Error Codes ---
E_ABI_MISMATCH = "E_ABI_MISMATCH"
E_CHECKSUM = "E_CHECKSUM"
E_UNIT_MISMATCH = "E_UNIT_MISMATCH"
E_TABLE_VERSION_MISMATCH = "E_TABLE_VERSION_MISMATCH"
E_AAD_MALFORMED = "E_AAD_MALFORMED"
E_NO_TABLE = "E_NO_TABLE"
E_NO_WRAP = "E_NO_WRAP"
E_NO_MANIFEST = "E_NO_MANIFEST"
E_NO_ENC = "E_NO_ENC"

# --- Download / Auth / State Error Codes ---
E_BUSY = "E_BUSY"
E_EXPIRED = "E_EXPIRED"
E_DEVICE_MISMATCH = "E_DEVICE_MISMATCH"
E_SN_MISMATCH = "E_SN_MISMATCH"
E_UNSEAL_FAILED = "E_UNSEAL_FAILED"
E_ALGO_LOAD = "E_ALGO_LOAD"
E_RUNTIME_LOAD = "E_RUNTIME_LOAD"
E_MODEL_NOT_FOUND = "E_MODEL_NOT_FOUND"
E_PERMISSION_DENIED = "PERMISSION_DENIED"
E_DOWNLOAD_FAILED = "E_DOWNLOAD_FAILED"
E_ALREADY_ISSUED = "E_ALREADY_ISSUED"

ERROR_HTTP_STATUS: Dict[str, int] = {
    E_BUSY: 409,
    E_ALREADY_ISSUED: 409,
    E_EXPIRED: 403,
    E_DEVICE_MISMATCH: 403,
    E_SN_MISMATCH: 403,
    E_PERMISSION_DENIED: 403,
    E_AAD_MALFORMED: 422,
    E_NO_TABLE: 422,
    E_NO_WRAP: 422,
    E_NO_MANIFEST: 422,
    E_NO_ENC: 422,
    E_CHECKSUM: 422,
    E_TABLE_VERSION_MISMATCH: 422,
    E_UNIT_MISMATCH: 422,
    E_ABI_MISMATCH: 422,
    E_MODEL_NOT_FOUND: 404,
    E_UNSEAL_FAILED: 500,
    E_ALGO_LOAD: 500,
    E_RUNTIME_LOAD: 500,
}


class ModelEdgeError(Exception):
    """Typed error carrying a stable machine-readable error code."""

    def __init__(
        self,
        code: str,
        message: str,
        http_status: Optional[int] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = (
            http_status if http_status is not None else ERROR_HTTP_STATUS.get(code, 500)
        )
        self.details = details or {}

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload
