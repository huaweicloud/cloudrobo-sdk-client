from unittest.mock import MagicMock

import pytest
import requests
from cloudrobo_core.sdk.config import Config
from cloudrobo_core.sdk.exceptions import AuthenticationError, ServiceError
from cloudrobo_core.sdk.http_client import HttpClient

URL = "https://api.example.com/v1/items"


def _response(status, url, location=None, body=b"{}"):
    resp = requests.Response()
    resp.status_code = status
    resp.url = url
    resp._content = body
    if location:
        resp.headers["Location"] = location
    return resp


def _client(*responses):
    config = MagicMock(spec=Config)
    config.ak, config.sk = "TESTAK", "TESTSK"
    config.log_traffic = False
    config.no_proxy = config.http_proxy = config.https_proxy = ""
    client = HttpClient(config, max_retries=0)
    sent = []
    queue = list(responses)

    def fake_request(method, url, **kwargs):
        sent.append((method, url, {**kwargs, "headers": dict(kwargs["headers"])}))
        return queue.pop(0)

    client.session = MagicMock()
    client.session.request.side_effect = fake_request
    return client, sent


@pytest.mark.parametrize(
    "location",
    ["/v1/moved", "https://api.example.com/v1/moved", "https://API.example.com:443/v1/moved"],
)
def test_same_origin_redirect_is_still_signed(location):
    client, sent = _client(_response(307, URL, location), _response(200, URL))
    client.request("POST", URL, json={"a": 1}, params={"p": "1"})
    _, _, kwargs = sent[1]
    assert "Access=TESTAK" in kwargs["headers"]["Authorization"]
    assert kwargs["data"] == b'{"a": 1}'
    assert kwargs["params"] == {"p": "1"}


def test_http_to_https_upgrade_is_still_signed():
    url = "http://api.example.com/v1/items"
    client, sent = _client(_response(302, url, URL), _response(200, URL))
    client.request("GET", url)
    assert "Authorization" in sent[1][2]["headers"]


@pytest.mark.parametrize(
    "location", ["https://other.example.net/f?sig=1", "https://api.example.com:8443/f?sig=1"]
)
def test_cross_origin_redirect_is_followed_without_credentials(location):
    client, sent = _client(_response(302, URL, location), _response(200, location, body=b"data"))
    result = client.request(
        "GET", URL, raw=True, params={"workspace_id": "w"}, headers={"Accept": "*/*"}
    )
    assert result == b"data"
    _, url, kwargs = sent[1]
    assert url == location
    assert kwargs["headers"] == {"Accept": "*/*"}
    assert "params" not in kwargs


def test_credentials_are_not_restored_when_redirected_back():
    other = "https://other.example.net/f"
    client, sent = _client(
        _response(302, URL, other), _response(302, other, URL), _response(200, URL)
    )
    client.request("GET", URL)
    assert "Authorization" not in sent[2][2]["headers"]


def test_body_is_not_forwarded_to_another_host():
    client, sent = _client(_response(307, URL, "https://other.example.net/f"))
    with pytest.raises(ServiceError, match="request body"):
        client.request("POST", URL, json={"secret": 1})
    assert len(sent) == 1


@pytest.mark.parametrize(
    "location",
    ["http://api.example.com/v1/items", "http://other.example.net/", "file:///etc/hosts"],
)
def test_https_downgrade_is_refused(location):
    client, sent = _client(_response(302, URL, location))
    with pytest.raises(ServiceError, match="insecure"):
        client.request("GET", URL)
    assert len(sent) == 1


def test_other_host_cannot_choose_a_uri_to_be_signed():
    other = "https://other.example.net/f"
    body = b'{"error_code": "APIGW.0301", "error_msg": "canonical_request:GET|/v1/chosen|"}'
    client, sent = _client(_response(302, URL, other), _response(401, other, body=body))
    with pytest.raises(AuthenticationError):
        client.request("GET", URL)
    assert len(sent) == 2
