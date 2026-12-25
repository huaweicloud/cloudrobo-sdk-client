from unittest.mock import MagicMock

import pytest
from cloudrobo_core.sdk import Config, HttpClient


def _make_mock_config():
    mock = MagicMock(spec=Config)
    mock.get_endpoint.side_effect = lambda svc: f"https://api.example.com/{svc}"
    mock.project_id = "proj1"
    return mock


class TestConfig:
    def test_get_endpoint(self):
        config = _make_mock_config()
        endpoint = config.get_endpoint("asset-manager")
        assert endpoint == "https://api.example.com/asset-manager"

    def test_project_id(self):
        config = _make_mock_config()
        assert config.project_id == "proj1"


class TestHttpClient:
    def setup_method(self):
        self.config = _make_mock_config()
        self.client = HttpClient(self.config)

    @staticmethod
    def _make_response(status_code=200, content=b"", json_data=None, text=""):
        resp = MagicMock()
        resp.status_code = status_code
        resp.content = content
        if json_data is not None:
            resp.json.return_value = json_data
        else:
            resp.json.side_effect = ValueError("no json")
        resp.text = text
        return resp

    def test_handle_response_raw_true_returns_raw_bytes(self):
        client = HttpClient.__new__(HttpClient)
        resp = self._make_response(200, content=b"\x50\x4b\x03\x04zip", text="decoded")
        assert client._handle_response(resp, raw=True) == b"\x50\x4b\x03\x04zip"

    def test_handle_response_default_returns_parsed_json(self):
        client = HttpClient.__new__(HttpClient)
        resp = self._make_response(200, content=b"ignored", json_data={"a": 1})
        assert client._handle_response(resp) == {"a": 1}

    def test_handle_response_default_falls_back_to_text(self):
        client = HttpClient.__new__(HttpClient)
        resp = self._make_response(200, content=b"ignored", text="not json")
        assert client._handle_response(resp) == "not json"

    def test_post_forwards_raw_to_request(self):
        client = HttpClient.__new__(HttpClient)
        client.request = MagicMock(return_value=b"x")
        result = client.post("http://example.com/x", json={"a": 1}, raw=True)
        client.request.assert_called_once_with(
            "POST", "http://example.com/x", json={"a": 1}, raw=True
        )
        assert result == b"x"

    def test_handle_response_409_preserves_code_description_and_solution(self):
        from cloudrobo_core.sdk.exceptions import ResourceConflictError

        client = HttpClient.__new__(HttpClient)
        resp = self._make_response(
            409,
            json_data={
                "error_code": "CloudRobo.04011042",
                "error_msg": "Robot SN SN-Z200-004 already issued.",
                "error_description": "Duplicate issuance for robot SN",
                "solution": "Reuse cached download or contact ops",
            },
        )
        with pytest.raises(ResourceConflictError) as exc:
            client._handle_response(resp)
        msg = str(exc.value)
        assert "CloudRobo.04011042" in msg
        assert "Robot SN SN-Z200-004 already issued." in msg
        assert "Duplicate issuance for robot SN" in msg
        assert "Reuse cached download or contact ops" in msg


class TestOBSClientEndpointAndSSL:
    def test_explicit_endpoint_and_env_precedence_and_real_config_tls(self, monkeypatch):
        import importlib
        import sys
        import types

        sdk_calls = []

        class _FakeSdkObsClient:
            def __init__(self, **kwargs):
                sdk_calls.append(kwargs)
                self.context = MagicMock()

        fake_obs_pkg = types.ModuleType("obs")
        fake_obs_pkg.ObsClient = _FakeSdkObsClient
        monkeypatch.setitem(sys.modules, "obs", fake_obs_pkg)
        sys.modules.pop("cloudrobo_core.sdk.obs_client", None)
        obs_mod = importlib.import_module("cloudrobo_core.sdk.obs_client")

        cfg = MagicMock(spec=Config)
        cfg.ak = "ak"
        cfg.sk = "sk"
        cfg.region = "cn-southwest-2"
        cfg.endpoints = {"cloudrobo-obs": "https://obs.{region}.cloud.example.org"}
        cfg.ca_bundle = ""
        cfg.verify_ssl = False

        monkeypatch.setenv("CLOUDROBO_ENDPOINT_CLOUDROBO_OBS", "https://obs.env2.example.org")
        monkeypatch.delenv("CLOUDROBO_OBS_ENDPOINT", raising=False)
        c1 = obs_mod.OBSClient(cfg, bucket_name="bkt")
        assert c1.endpoint == "https://obs.env2.example.org"
        assert sdk_calls[-1]["ssl_verify"] is False

        c2 = obs_mod.OBSClient(cfg, bucket_name="bkt", endpoint="https://obs.cli.example.org")
        assert c2.endpoint == "https://obs.cli.example.org"
