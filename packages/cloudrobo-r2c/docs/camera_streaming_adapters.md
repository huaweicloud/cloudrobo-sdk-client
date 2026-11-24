# 硬件适配器相机推流支持分析

> 分析日期：2026-11-24
> 代码基线：`dev1124` @ `9dce624`
> 分析范围：`packages/cloudrobo-r2c/src/cloudrobo_r2c/robots/` 及相机推流链路
> 性质：静态代码分析结论。文中行号随代码演进可能漂移，引用前请以当前分支为准。
> 更新：2026-11-24 `Moz1HardwareAdapter`、`S05HardwareAdapter` 已完成 `ICameraFrameSource` 实现（支持视频流）。

## 1. 结论摘要

R2C SDK 的相机推流依赖硬件适配器实现 `ICameraFrameSource` 协议。当前 16 个注册适配器类型中：

| 状态 | 数量 | 适配器 |
| --- | --- | --- |
| 支持视频流 | 9 | `dummy`、`lerobot`、`ros2`、`ur5e_rtde`、`flexiv`、`zenoh_ros1`、`q25`（UDP+RTSP）、`moz1`、`s05` |
| 部分支持（有相机采集、无共享帧槽，推流不可用） | 3 | `a1z`、`jaka`、`q25_ros2` |
| 不支持（无实时相机帧源） | 4 | `playback`、`raw_sdk`、`tsd`、`xifeng` |

其中 `q25`（UDP+RTSP）适配器类本身已完整实现协议，但 entry point 工厂函数存在签名覆盖缺陷，标准创建路径会失败，详见第 6 节。

## 2. 判断标准

### 2.1 接口契约

视频流的唯一运行时契约是 `ICameraFrameSource`（`src/cloudrobo_r2c/core/interfaces.py:186-208`）：

```python
@runtime_checkable
class ICameraFrameSource(Protocol):
    def get_latest_frame(self, camera_id: str) -> Optional["np.ndarray"]: ...
    def get_latest_timestamp(self, camera_id: str) -> float: ...
```

要点：

- 它是 `Protocol` 而非抽象基类，**不要求显式继承**；实现了这两个方法即满足鸭子类型。
- 基类 `IRobotHardwareAdapter`（`core/interfaces.py:31-95`）只声明 `connect` / `disconnect` / `get_observation` / `send_action`，**不含任何相机方法**。
- 因此“未实现视频流”表现为适配器上**完全不存在** `get_latest_frame` / `get_latest_timestamp`，而不是继承到空实现或抛 `NotImplementedError`。
- 约定：帧数据为 BGR `(H, W, 3) uint8`，返回副本以避免与采集线程竞争；`camera_id` 需与 `camera_streaming.camera_device_map` 的 key 对应。
- `@runtime_checkable` 的 `isinstance` 只检查方法属性是否存在，**不校验签名**（如 JAKA 内部的 `OpenCVCamera.get_latest_frame()` 无 `camera_id` 参数，不能直接作为适配器实现）。

### 2.2 运行时检测链路

1. `client/session.py:717-720`：`frame_source = adapter if isinstance(adapter, ICameraFrameSource) else None`，随后注入 `CameraManager`。
2. `camera/camera_manager.py:213-222`：`_frame_source is None` 时输出告警 `Hardware adapter does not implement ICameraFrameSource; camera streaming will be unavailable`，直接 `return`，**不上报 `device/camera_capability`、不订阅 `CAMERA_START`**。
3. `camera/camera_manager.py:467-473`：即使绕过初始化手动启动某路相机，也会抛 `RuntimeError`。

### 2.3 配置前提

顶层 `camera_streaming` 段（`common/robot_config_schema.py:178-224`）是启用推流服务的开关；未配置该段时 SDK 不启动推流。当前样例中 `dummy` 与 `lerobot` 配置了完整段落，其余已支持适配器（`flexiv`、`ur5e`、`ros2`、`zenoh_ros1`、`q25`）需自行补充配置。

## 3. 支持矩阵

| `hardware.type` | 适配器类 | 机器人 / 场景 | 视频流 | 帧源 | 关键位置 |
| --- | --- | --- | --- | --- | --- |
| `dummy` | `DummyRobotHardwareAdapter` | 模拟机器人 | 支持（鸭子类型） | V4L2 / RealSense / mp4 / 图片 / 随机图 | `dummy_robot.py:318-327` |
| `lerobot` | `LeRobotHardwareAdapter` | SO101、A1Z（LeRobot 插件） | 支持 | LeRobot `robot.cameras` | `lerobot_hardware_adapter.py:362-379` |
| `ros2` | `Ros2HardwareAdapter` | UR5e / JAKA Mini2（ROS2） | 支持 | `camera_subscriptions`（`sensor_msgs/Image`、`CompressedImage`） | `ros2_hardware_adapter.py:940-952` |
| `ur5e_rtde` | `UR5eHardwareAdapter` | UR5e（RealSense） | 支持（鸭子类型） | `hardware.config.cameras` → `RealSenseCamera` | `ur5e/ur5e_adapter.py:335-351` |
| `flexiv` | `FlexivHardwareAdapter` | Flexiv Rizon4 | 支持 | `hardware.config.cameras`（V4L2） | `flexiv_hardware_adapter.py:563-586` |
| `q25` | `Q25HardwareAdapter`（UDP/RTSP 版） | Q25 Ultra | 支持（类实现完整，工厂入口有缺陷） | RTSP `main_cam/front_cam/back_cam` | `q25/q25_hardware_adapter.py:713-726` |
| `q25_ros2` | `Q25HardwareAdapter`（ROS2 版） | Q25 Ultra | 部分支持 | ROS2 `/camera/image_raw`，仅 JPEG bytes | `q25_hardware_adapter.py:274-286`、`:484-495` |
| `zenoh_ros1` | `ZenohRos1HardwareAdapter` | R1（HDAS，ROS1） | 支持 | `zenoh_ros1_config` 中 Image / CompressedImage 订阅 | `zenoh_ros1_adapter.py:429-455` |
| `moz1` | `Moz1HardwareAdapter` | Moz1 | 支持 | SDK `capture_observation()` 帧槽，按需刷新 | `moz1_hardware_adapter.py:279-340` |
| `s05` | `S05HardwareAdapter` | 华沿 S05 | 支持 | RealSense pipeline 帧槽，按需刷新 | `s05_hardware_adapter.py:345-389` |
| `a1z` | `A1ZHardwareAdapter` | GALAXEA A1Z | 部分支持 | 内部 `_CameraSlot` + 采集线程，仅进 observation | `a1z_hardware_adapter.py:198-256` |
| `jaka` | `JakaHardwareAdapter` | JAKA Mini2 | 部分支持 | `OpenCVCamera`，仅进 observation | `jaka/jaka_adapter.py:191-196` |
| `playback` | `PlaybackRobotAdapter` | 录制回放 | 不支持 | 无实时帧源 | `playback_adapter.py:77-92` |
| `raw_sdk` | `VendorSDKHardwareAdapter` | 厂商 SDK 模板 | 不支持 | 无帧槽 | `vendor_sdk_hardware_adapter.py:31` |
| `tsd` | `TSDHardwareAdapter` | TSD | 不支持 | 无相机逻辑 | `tsd/tsd_hardware_adapter.py:174` |
| `xifeng` | `XifengHardwareAdapter` | 隙锋人形 | 不支持 | 仅点云、无 RGB | `xifeng/xifeng_adapter.py:79` |

## 4. 未支持适配器详解

### 4.1 部分支持：有相机采集，但未暴露共享帧槽

这 3 个适配器的共性是：相机已由适配器独占打开，图像能随 `get_observation()` 上云，但适配器类未实现协议两个方法，`isinstance(adapter, ICameraFrameSource)` 为 `False`，LiveKit 推流无法启动。

#### A1ZHardwareAdapter（`a1z`）

- **现状**：内部已有 `_CameraSlot`（`a1z_hardware_adapter.py:45`）和采集线程（`:392-488`），是全仓最接近完成的实现。
- **缺口**：帧槽仅在 `get_observation()` 内读取并写入 `result[name]`（`:198-256`），未暴露 `get_latest_frame(camera_id)` / `get_latest_timestamp(camera_id)`。
- **影响**：相机图像只走 observation 上行，无法推流。
- **改造量**：小。把已有 `_CameraSlot` 按 `camera_id` 暴露为协议方法即可。

#### JakaHardwareAdapter（`jaka`）

- **现状**：持有 `Dict[str, OpenCVCamera]`（`jaka/jaka_adapter.py:77-79`），相机对象自带后台采集线程。
- **缺口**：适配器只在 `get_observation()` 中遍历取帧（`:191-196`）；适配器自身无协议方法。且 `OpenCVCamera.get_latest_frame()`（`jaka/opencv_camera.py:85`）**不带 `camera_id` 参数**。
- **影响**：同上。
- **改造量**：小。在适配器层做 `camera_id → OpenCVCamera` 映射并转发；注意签名必须是 `(camera_id)`。

#### Q25HardwareAdapter（ROS2 版，`q25_ros2`）

- **现状**：ROS2 节点订阅 `/camera/image_raw`，回调中将图像编码为 JPEG bytes（`q25_hardware_adapter.py:274-286`），`get_observation()` 放入 `images.color.front`（`:484-495`）。
- **缺口**：没有 BGR 帧槽，也没有协议方法；数据在入口处已被编码。
- **影响**：图像只走 observation 上行，推流不可用。
- **改造量**：中等。可复用 `ZenohRos1HardwareAdapter` 的解码思路（`zenoh_ros1_adapter.py:549-569`），在回调中解码并写帧槽；需注意避免重复解码开销。

### 4.2 不支持：无实时相机帧源

| 适配器 | 说明 |
| --- | --- |
| `PlaybackRobotAdapter` | `get_observation()` 仅按索引回放录制字典（`playback_adapter.py:77-92`）。历史 observation 即使含图像，也不是实时视频流。 |
| `VendorSDKHardwareAdapter` | 纯转发模板（`vendor_sdk_hardware_adapter.py:31`），只实现四个基础方法，子类需自行实现协议。 |
| `TSDHardwareAdapter` | 全文无相机 / 图像 / 帧逻辑（`tsd/tsd_hardware_adapter.py:174`）。 |
| `XifengHardwareAdapter` | 继承 `VendorSDKHardwareAdapter`；`xifeng/robot_real.py:13` 明确注明机器人数据无 RGB（仅点云），mock 日志亦为 “no images”。 |

这 4 个适配器无法仅靠适配器改造获得推流能力，需要先具备相机硬件或图像数据源。

## 5. 补齐改造建议

Moz1 与 S05 已完成改造（2026-11-24），均采用“按需拉取”范式：`get_observation()` 旁路写帧槽，`get_latest_frame()` 在帧过期时按 `camera_streaming_fps`（默认 30）节流重新采集，并用 `_capture_lock` 串行化 SDK 调用。Moz1 复用 `capture_observation()`（`moz1_hardware_adapter.py:279-340`）；S05 直接调用 RealSense `pipeline.wait_for_frames(timeout_ms=1000)` 并复用其 BGR 帧源（`s05_hardware_adapter.py:345-389`）。两者的 `camera_streaming` 段分别见 `robot_moz1_config.yaml`、`robot_s05_config.yaml`（默认 `enabled: false`）。

对其余 3 个适配器，统一改造模式：

1. 在适配器内维护带锁的帧槽：`Dict[str, np.ndarray]` + `Dict[str, float]`（`time.monotonic()`）。
2. 采集侧写入时保存 BGR 副本；读取侧用 `get_latest_frame(camera_id)` 返回副本，`get_latest_timestamp(camera_id)` 返回时间戳（无帧返回 `0.0`）。
3. `camera_id` 必须与 `camera_streaming.camera_device_map` 的 key 一致，否则 `CameraCapture` 取不到帧。
4. 在 `robot_config.yaml` 中补充 `camera_streaming` 段，设置 `enabled: true` 及对应映射。
5. 验证 `isinstance(adapter, ICameraFrameSource)` 为 `True`，且 `CameraManager.initialize()` 不再打印 “camera streaming will be unavailable”。

参考实现：

- 最完整的最小范式：`LeRobotHardwareAdapter`（`lerobot_hardware_adapter.py:362-379`）与 `A1ZHardwareAdapter` 已有的 `_CameraSlot`。
- ROS 图像订阅转 BGR 帧槽：`ZenohRos1HardwareAdapter`（`zenoh_ros1_adapter.py:429-455`、`:549-569`）。
- RealSense 转发封装：`UR5eHardwareAdapter`（`ur5e/ur5e_adapter.py:335-351`）。
- 按需刷新（无独立相机 API）：`Moz1HardwareAdapter`（`moz1_hardware_adapter.py:279-340`）。
- RealSense pipeline 按需拉取：`S05HardwareAdapter`（`s05_hardware_adapter.py:345-389`）。

优先级建议：`a1z` → `jaka` → `q25_ros2`（按现有帧槽复用程度与改造量排序）。

## 6. 已知缺陷

### 6.1 `q25` entry point 工厂被重复定义覆盖

`q25/q25_hardware_adapter.py` 中 `create_q25_adapter` 定义了两次：

- 第 23 行：`def create_q25_adapter(config: Mapping[str, Any], **extra_kwargs)`，支持 `config=` 关键字。
- 第 817 行：`def create_q25_adapter(robot_ip=..., robot_port=..., camera_enabled=..., ...)`，**后定义覆盖前者**，不接受 `config=`。

`RobotFactory` 以 `factory(config=dict(adapter_cfg), **extra_kwargs)` 调用（`robot_factory.py:238`），因此 `hardware.type: q25` 的标准创建路径会抛：

```
TypeError: create_q25_adapter() got an unexpected keyword argument 'config'
```

**结论**：类实现支持 RTSP 推流，但入口不可用。修复方式二选一：删除第 23 行重复定义，或让第 817 行定义兼容 `config=` 参数。

### 6.2 `q25_ros2` 在无 `rclpy` 环境导入失败

`q25_hardware_adapter.py` 顶部以 `try: import rclpy ... except ImportError: rclpy = None; Node = None` 兜底，但随后仍有 `class _Q25RosNode(Node)`。未安装 `rclpy` 时导入模块直接抛 `TypeError: NoneType takes no arguments`。这不改变“不支持推流”的结论，但会使该 entry point 在无 ROS2 环境不可用。

## 7. 测试与验证

当前 `packages/cloudrobo-r2c/tests/` 仅有 `test_adapter_registry.py`，覆盖 entry point 解析，**没有针对 `ICameraFrameSource` / `get_latest_frame` / 推流能力的测试**。上述能力矩阵目前只能靠源码静态判断，建议补充参数化测试。

静态自检示例：

```python
from cloudrobo_r2c.core.interfaces import ICameraFrameSource

REQUIRED = ("get_latest_frame", "get_latest_timestamp")

def supports_camera_stream(cls) -> bool:
    return all(hasattr(cls, name) for name in REQUIRED)
```

运行时验证（需安装 `camera` extra 及对应适配器依赖）：

```python
from cloudrobo_r2c.robots.dummy_robot import DummyRobotHardwareAdapter
from cloudrobo_r2c.core.interfaces import ICameraFrameSource

adapter = DummyRobotHardwareAdapter.__new__(DummyRobotHardwareAdapter)
assert hasattr(adapter, "get_latest_frame")
assert hasattr(adapter, "get_latest_timestamp")
```

注意：`@runtime_checkable` 的 `isinstance` 不校验方法签名，测试中应同时检查 `inspect.signature`，避免出现 `jaka` 那种“方法名存在但参数不符”的假阳性。

## 8. 附录：能力判断速查

- 判断推流是否可用：`isinstance(adapter, ICameraFrameSource)`。
- 判断链路：`session.py` 注入 → `CameraManager.initialize()` 能力上报 → 云端 `CAMERA_START` → `CameraCapture` 调用 `get_latest_frame(camera_id)`。
- 配置开关：`camera_streaming.enabled` + `camera_device_map`（`common/robot_config_schema.py:178-224`）。
- 能力上报 topic：`{project}/{device}/device/camera_capability`。