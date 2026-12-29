"""Security regression tests for local-only default bind addresses."""

from __future__ import annotations

from pathlib import Path

import pytest
from cloudrobo_r2c.robots.q25 import q25_hardware_adapter as q25_adapter_module
from cloudrobo_r2c.robots.q25.q25_client import DEFAULT_LISTEN_IP
from cloudrobo_r2c.robots.q25.q25_hardware_adapter import (
    Q25HardwareAdapter,
    Q25HardwareConfig,
)


def test_q25_default_listen_ip_is_loopback() -> None:
    assert DEFAULT_LISTEN_IP == "127.0.0.1"


def test_q25_hardware_config_default_listen_ip_is_loopback() -> None:
    assert Q25HardwareConfig().listen_ip == "127.0.0.1"


def test_q25_hardware_adapter_reads_listen_ip_from_config() -> None:
    adapter = Q25HardwareAdapter({"listen_ip": "10.0.0.5"})

    assert adapter._config.listen_ip == "10.0.0.5"


def test_q25_connect_passes_configured_listen_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = {}

    class StopBeforeConnect(Exception):
        pass

    class FakeClient:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)
            raise StopBeforeConnect

    monkeypatch.setattr(q25_adapter_module, "Q25UDPClient", FakeClient)
    adapter = Q25HardwareAdapter({"listen_ip": "10.0.0.5", "listen_port": 43894})

    with pytest.raises(StopBeforeConnect):
        adapter.connect()

    assert captured["listen_ip"] == "10.0.0.5"
    assert captured["listen_port"] == 43894


def test_genisom_native_backend_passes_specific_bind_address() -> None:
    from cloudrobo_r2c.robots.genisom.l1.backend import NativeBackend

    backend = NativeBackend("127.0.0.1", 8081, 8080, False, False, False)

    assert backend.argv[backend.argv.index("--bind") + 1] == "127.0.0.1"


def test_r2c_source_has_no_all_zero_bind_literal() -> None:
    source_root = Path(__file__).resolve().parents[1] / "src"
    text_suffixes = {".py", ".yaml", ".yml", ".json", ".json5"}
    all_zero_ip = ".".join(["0"] * 4)
    hits = [
        str(path)
        for path in source_root.rglob("*")
        if path.suffix in text_suffixes
        and all_zero_ip in path.read_text(encoding="utf-8", errors="ignore")
    ]

    assert hits == []
