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
# str responses are passed through untouched (no JSON sniffing)
# ---------------------------------------------------------------------------


def test_infer_returns_json_text_response_for_json_unpack():
    """JSON 文本响应原样返回，交给后续的 json_unpack 解码。"""
    reply = '{"actions": [0.1, 0.2], "done": false}'
    client, socket = _client(reply)

    response = client.infer({"obs": 1})

    assert response == reply
    assert json_unpack(response) == {"actions": [0.1, 0.2], "done": False}
    # 文本负载不触发任何关闭：连接保持（lazy_resident）
    assert not socket.closed


def test_infer_json_text_roundtrips_a_json_pack_request():
    """json_pack 请求（JSON 文本）→ JSON 文本响应 → json_unpack 全链路。"""
    reply = json_pack({"actions": [1, 2, 3], "note": "左臂"})
    client, socket = _client(reply)

    response = client.infer(json_pack({"obs": [0.5]}))

    assert isinstance(socket.sent[0], str)
    assert json_unpack(response) == {"actions": [1, 2, 3], "note": "左臂"}


def test_infer_passes_plain_text_through_without_judging_it():
    """非 JSON 的文本同样原样返回：infer 不把任何 str 当作服务端错误。"""
    client, socket = _client("model not loaded")

    assert client.infer({"obs": 1}) == "model not loaded"
    assert not socket.closed


def test_infer_never_parses_the_response(monkeypatch):
    """infer 不尝试读 JSON：即使 json.loads 不可用，文本响应也原样返回。"""
    import json

    def _must_not_be_called(_obj, *args, **kwargs):
        raise AssertionError("infer must not parse the response as JSON")

    monkeypatch.setattr(json, "loads", _must_not_be_called)
    client, _ = _client('{"actions": [0.1, 0.2]}')

    assert client.infer({"obs": 1}) == '{"actions": [0.1, 0.2]}'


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


def test_ssl_context_verifies_certificate_and_hostname_by_default(monkeypatch):
    monkeypatch.delenv("CLOUDROBO_CA_BUNDLE", raising=False)
    context = create_ssl_context()

    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED
