import pytest
import requests
from cloudrobo_core.sdk.http_client import HttpClient


@pytest.mark.parametrize(
    "params",
    [
        None,
        {},
        {"a": None},
        {"a": 1, "b": None},
        {"a": [1, None, 2]},
        {"a": True, "b": 0, "c": ""},
        {"a": "x y/中"},
    ],
)
@pytest.mark.parametrize("url", ["https://h/p", "https://h/p?z=1"])
def test_signed_query_matches_sent_query(url, params):
    sent = requests.Request("GET", url, params=params).prepare().url
    assert HttpClient._build_sign_url(url, params) == sent
