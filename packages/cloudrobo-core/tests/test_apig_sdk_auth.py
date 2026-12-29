import logging
import re
from unittest.mock import MagicMock

from cloudrobo_core.sdk import Config, HttpClient

AK = "test-access-key"
SK = "test-secret-key"


def _response(status_code, headers=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.content = b"ok"
    return resp


def test_debug_log_has_no_credentials_across_redirect(caplog):
    config = MagicMock(spec=Config)
    config.ak = AK
    config.sk = SK
    config.log_traffic = False
    config.no_proxy = config.http_proxy = config.https_proxy = ""
    client = HttpClient(config)

    sent = []
    responses = [_response(302, {"Location": "/v1/moved"}), _response(200)]

    def fake_request(method, url, **kwargs):
        sent.append(kwargs["headers"]["Authorization"])
        return responses[len(sent) - 1]

    client.session = MagicMock()
    client.session.request.side_effect = fake_request

    with caplog.at_level(logging.DEBUG):
        client.request("GET", "https://api.example.com/v1/items", raw=True)

    signatures = [re.search(r"Signature=([0-9a-f]{64})$", auth).group(1) for auth in sent]
    assert len(signatures) == 2
    assert "APIG string_to_sign" in caplog.text
    for secret in (AK, SK, *signatures):
        assert secret not in caplog.text
