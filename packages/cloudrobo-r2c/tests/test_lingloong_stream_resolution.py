"""灵龙三路相机 LiveKit 推流的分辨率约束。

需求：三路推流的最大分辨率不超过 640x480；不强制宽高比，但画面不得拉伸
（推流宽高比必须与相机源帧一致）。推流缩放只作用于 LiveKit 推流，观测
（``images.color.*``）仍使用相机原始分辨率。
"""

from pathlib import Path

import pytest
import yaml

_PKG_ROOT = Path(__file__).resolve().parents[1]
ROBOT_CONFIG = _PKG_ROOT / "examples" / "lingloong" / "config" / "robot_config.yaml"

MAX_WIDTH = 640
MAX_HEIGHT = 480

# camera_id → 内参子项里的相机名（extensions.intrinsics_<cam>_hw 为源帧 [h, w]）
_INTRINSICS_NAME = {
    "front": "cam_high",
    "left_wrist": "cam_left_wrist",
    "right_wrist": "cam_right_wrist",
}


def _load_config():
    return yaml.safe_load(ROBOT_CONFIG.read_text(encoding="utf-8"))


def _source_hw(config, camera_id):
    """相机源帧分辨率 (height, width)，取自上传的内参 hw 子项。"""
    target = f"extensions.intrinsics_{_INTRINSICS_NAME[camera_id]}_hw"
    for item in config["device_to_r2c"]["mappings"]:
        if item.get("target_key") == target:
            height, width = item["source_value"]
            return int(height), int(width)
    raise AssertionError(f"{ROBOT_CONFIG} 缺少 {target}")


def _transform_names(mapping):
    """mapping 的变换名列表；与 config_mapper 一致，支持 transform/transforms、
    字符串（可带 ":参数"）、字符串列表与单键映射列表。"""
    names = []
    for key in ("transforms", "transform"):
        raw = mapping.get(key)
        if raw is None:
            continue
        for item in ([raw] if isinstance(raw, (str, dict)) else list(raw)):
            if isinstance(item, dict):
                names.append(next(iter(item), ""))
            else:
                names.append(str(item).strip())
    return names


@pytest.mark.parametrize("camera_id", sorted(_INTRINSICS_NAME))
def test_stream_size_capped_at_640x480_and_keeps_source_aspect(camera_id):
    config = _load_config()
    override = config["camera_streaming"]["camera_overrides"][camera_id]
    width, height = int(override["width"]), int(override["height"])
    src_height, src_width = _source_hw(config, camera_id)

    assert 0 < width <= MAX_WIDTH, (camera_id, width, height)
    assert 0 < height <= MAX_HEIGHT, (camera_id, width, height)

    # 等比缩放到整数像素：w*H 与 h*W 的差不应超过一个像素的量化误差；
    # 拉伸（如 960x540 → 640x480）会相差十几万像素。
    assert abs(width * src_height - height * src_width) <= max(src_width, src_height), (
        camera_id,
        (width, height),
        (src_width, src_height),
    )


def test_default_stream_size_capped_at_640x480():
    streaming = _load_config()["camera_streaming"]
    assert int(streaming["default_width"]) <= MAX_WIDTH
    assert int(streaming["default_height"]) <= MAX_HEIGHT


def test_every_streamed_camera_has_explicit_size_override():
    # 未覆盖的相机会退回 default_width/height（4:3），16:9 源会被拉伸。
    streaming = _load_config()["camera_streaming"]
    assert set(streaming["camera_overrides"]) == set(streaming["camera_device_map"])


@pytest.mark.parametrize("camera_id", sorted(_INTRINSICS_NAME))
def test_observation_images_are_not_resized(camera_id):
    # 观测走 device_to_r2c 的 images.color.*，不得带 resize 变换。
    target = f"images.color.{camera_id}"
    mappings = [
        item
        for item in _load_config()["device_to_r2c"]["mappings"]
        if item.get("target_key") == target
    ]
    assert len(mappings) == 1, target
    resized = [name for name in _transform_names(mappings[0]) if name.split(":")[0] == "resize"]
    assert resized == [], (target, mappings[0].get("transforms"))
