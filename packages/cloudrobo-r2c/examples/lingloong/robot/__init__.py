"""lingloong_robot — 灵龙-H R2C 适配器包（out-of-tree example adapter）。

包根即本目录（examples/lingloong/robot），以三方适配器模式经 entry-points
注册（与 examples/songyi/robot 同模式）：

    安装：uv pip install -e examples/lingloong/robot   （或 pip install -e ...）
    entry points（r2c_sdk.adapters）：
        lingloong       → 真机（linglong_h_sdk UDP SDK，懒加载）
        lingloong_mock  → 软件仿真（无 SDK / 无 socket，进程内闭环）
"""

from .lingloong_adapter import (
    LINGLOONG_JOINT_NAMES,
    LingLoongHardwareAdapter,
    LingLoongMockAdapter,
    create_lingloong_adapter,
    create_lingloong_mock_adapter,
)
from .navigation_state import NavigationState

__all__ = [
    "LINGLOONG_JOINT_NAMES",
    "LingLoongHardwareAdapter",
    "LingLoongMockAdapter",
    "NavigationState",
    "create_lingloong_adapter",
    "create_lingloong_mock_adapter",
]
