"""Check the shipped L1 configurations against the installed entry points."""

import pytest
from cloudrobo_r2c.cloudroboclient import load_yaml
from cloudrobo_r2c.robots.genisom.l1 import CONFIG_DIR
from cloudrobo_r2c.robots.genisom.l1.adapter import GenisomL1Adapter
from cloudrobo_r2c.robots.robot_factory import AdapterRegistry, RobotFactory


@pytest.mark.parametrize(
    "profile", ["genisom_l1", "genisom_l1_vln", "genisom_l1_safety", "genisom_l1_stand"]
)
def test_registered_device_profiles_default_to_dry_run(profile, monkeypatch):
    config = load_yaml(CONFIG_DIR / f"{profile}.yaml")
    assert config["hardware"]["type"] == profile
    assert profile in AdapterRegistry.available_types()
    assert config["runtime"]["dry_run"] is True
    assert config["hardware"]["config"]["allow_motion"] is False
    monkeypatch.delenv("GENISOM_L1_HOST", raising=False)
    monkeypatch.delenv("GENISOM_L1_RTSP_URL", raising=False)
    with pytest.raises(ValueError, match="GENISOM_L1_HOST"):
        RobotFactory.create_hardware_adapter(config)
    monkeypatch.setenv("GENISOM_L1_HOST", "127.0.0.1")
    if profile == "genisom_l1_vln":
        with pytest.raises(ValueError, match="GENISOM_L1_RTSP_URL"):
            RobotFactory.create_hardware_adapter(config)
        monkeypatch.setenv("GENISOM_L1_RTSP_URL", "rtsp://127.0.0.1/example")
    # Construction is offline. Connecting is a separate operation.
    adapter = RobotFactory.create_hardware_adapter(config)
    assert isinstance(adapter, GenisomL1Adapter)
    assert adapter.allow_motion is False
