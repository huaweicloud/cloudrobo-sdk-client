"""TLS context and CA bundle settings for inference clients."""

from __future__ import annotations

import os
import ssl
from typing import Optional

# This cipher list only constrains TLS 1.2. TLS 1.3 suites stay available.
CIPHERS = (
    "ECDHE-ECDSA-AES256-GCM-SHA384:"
    "ECDHE-RSA-AES256-GCM-SHA384:"
    "ECDHE-ECDSA-CHACHA20-POLY1305:"
    "ECDHE-RSA-CHACHA20-POLY1305"
)


def ca_bundle() -> Optional[str]:
    return os.environ.get("CLOUDROBO_CA_BUNDLE") or None

def create_ssl_context() -> ssl.SSLContext:
    """Create a WSS context that validates the certificate and server name."""
    context = ssl.create_default_context(cafile=ca_bundle())
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.set_ciphers(CIPHERS)
    context.options |= ssl.OP_NO_COMPRESSION
    context.options |= ssl.OP_CIPHER_SERVER_PREFERENCE
    return context
