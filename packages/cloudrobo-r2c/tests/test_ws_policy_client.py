"""Tests for the WebSocket policy client and the ``wss://`` SSL context.

No network is involved: the underlying WebSocket connection is replaced by a
fake socket that replays canned frames.
"""

from __future__ import annotations

import ssl
import sys
from pathlib import Path

import pytest

pytest.importorskip("websockets.sync.client")

_PKG_ROOT = Path(__file__).resolve().parents[1]
_SRC = _PKG_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
sys.meta_path = [f for f in sys.meta_path if "editable" not in type(f).__name__.lower()]

from cloudrobo_r2c.core.transformers import json_pack, json_unpack  # noqa: E402
from cloudrobo_r2c.inference.route_config import ProtocolConfig  # noqa: E402
from cloudrobo_r2c.inference.tls import create_ssl_context  # noqa: E402
from cloudrobo_r2c.inference.ws_policy_client import WebSocketPolicyClient  # noqa: E402


class _FakeSocket:
    """Stands in for the ``websockets`` connection: replays canned frames."""

    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.sent = []
        self.closed = False

    def send(self, payload) -> None:
        self.sent.append(payload)

    def recv(self, timeout=None):
        return self.responses.pop(0)

    def close(self) -> None:
        self.closed = True


def _client(*responses):
    # ``lazy_resident`` keeps the connection open across ``infer`` calls, so
    # one fake socket serves a whole test.
    protocol = ProtocolConfig(
        type="wss", endpoint="wss://inference.invalid/policy", connect_strategy="lazy_resident"
    )
    client = WebSocketPolicyClient(protocol)
    socket = _FakeSocket(*responses)
    client._client = socket  # already "connected": infer must not dial out
    return client, socket


# ---------------------------------------------------------------------------
# String responses: JSON text payload vs. service-side error message
# ---------------------------------------------------------------------------


def test_infer_returns_json_text_response_for_json_unpack():
    """JSON 文本响应是数据：原样返回，交给后续的 json_unpack 解码。"""
    reply = '{"actions": [0.1, 0.2], "done": false}'
    client, socket = _client(reply)

    response = client.infer({"obs": 1})

    assert response == reply
    assert json_unpack(response) == {"actions": [0.1, 0.2], "done": False}
    # JSON 负载不是错误：连接保持（lazy_resident），未被判为服务端错误
    assert not socket.closed


def test_infer_json_text_roundtrips_a_json_pack_request():
    """json_pack 请求（JSON 文本）→ JSON 文本响应 → json_unpack 全链路。"""
    reply = json_pack({"actions": [1, 2, 3], "note": "左臂"})
    client, socket = _client(reply)

    response = client.infer(json_pack({"obs": [0.5]}))

    assert isinstance(socket.sent[0], str)
    assert json_unpack(response) == {"actions": [1, 2, 3], "note": "左臂"}


def test_infer_still_raises_for_plain_error_text():
    client, socket = _client("model not loaded")

    with pytest.raises(RuntimeError, match="Inference service error: model not loaded"):
        client.infer({"obs": 1})
    assert socket.closed


def test_infer_binary_response_is_returned_unchanged():
    reply = b"\x81\xa1a\x01"
    client, _ = _client(reply)

    assert client.infer({"obs": 1}) == reply


# ---------------------------------------------------------------------------
# TLS context
# ---------------------------------------------------------------------------


def test_ssl_context_does_not_cap_the_tls_version():
    """不锁定上限：仅支持 TLS 1.3 的推理服务也能协商到 TLS 1.3。"""
    context = create_ssl_context()

    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    # No pinned maximum: the handshake is free to negotiate TLS 1.3 with a
    # service that only offers it.
    assert context.maximum_version == ssl.TLSVersion.MAXIMUM_SUPPORTED


def test_ssl_context_still_tolerates_self_signed_certificates():
    context = create_ssl_context()

    assert context.check_hostname is False
    assert context.verify_mode == ssl.CERT_NONE
