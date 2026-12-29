# 灵龙-H（LingLoong-H）R2C 接入启动指南

灵龙-H 全身（双臂 7+7 / 腰 4 / 头 2 / 双夹爪 / 末端位姿 / 底盘）经官方
`linglong_h_sdk`（UDP：控制 3336、状态 3333、模式 4141、底盘 TCP
19205/19204）接入 cloudrobo-r2c。适配器以**三方 out-of-tree 包**经
entry-points 注册（与 `examples/songyi/robot` 同模式）：

| entry point | 说明 |
|---|---|
| `lingloong` | 真机（`hardware.type: "lingloong"`） |
| `lingloong_mock` | 软件仿真，无 SDK/无 socket（`hardware.type: "lingloong_mock"`） |

## 0. 前置准备

```bash
# 1. 激活环境（editable 安装 hw-cloudrobo-r2c）
cd <repo>/packages/cloudrobo-r2c
pip install -e ".[client,cloud-adapter]"      # 源码改动即时生效

# 说明：editable 安装需要构建期依赖 setuptools>=80 + grpcio-tools==1.80.0
# （pyproject build-system，编译 protobuf）。现场若 pip 源拿不到 grpcio-tools，
# 可把 <repo>/packages/cloudrobo-r2c/src 直接加入 venv 的 sys.path
# （site-packages 下放一个只含该路径的 .pth 文件），效果等同 editable：
# 运行时使用仓库源码，改代码无需重新安装。

# 2. 安装本适配器包（注册 entry points）
uv pip install -e examples/lingloong/robot    # 或 pip install -e ...

# 3. 灵龙 SDK 交付目录（纯 Python 模块，需 numpy/PyYAML）
#    robot_config.yaml 的 config.sdk_root 指向其根目录
#    （linglong_h_sdk/ 的上一级）。SDK 不随仓库分发，路径按
#    「SDK 路径配置」一节在本机填写（本机路径或环境变量）。

# 4. 确认本体网络可达（默认 192.168.1.28；底盘 192.168.1.204）
ping 192.168.1.28
```

### SDK 路径配置（绝对路径怎么填）

仓库不内置厂商 SDK，也不写死任何本机路径。`sdk_root` 填**本机路径**（绝对路径，
或以配置文件所在目录为基准的相对路径），指向解压后的 SDK 交付根目录
（该目录下应有 `linglong_h_sdk/`）。三种写法：

1. **直接改配置**：编辑 `examples/lingloong/config/robot_config.yaml`，
   把 `hardware.config.sdk_root` 改成本机路径，例如
   Linux `/opt/linglong_h_python_sdk_20261130`、Windows
   `D:/sdk/linglong_h_python_sdk_20261130`（YAML 中用 `/`，不要用 `\`）。
2. **环境变量**（推荐，不改仓库文件）：`sdk_root` 留空，运行前设置
   `LINGLOONG_SDK_ROOT`，适配器启动时会自动读取：
   `export LINGLOONG_SDK_ROOT=/opt/linglong_h_python_sdk_20261130`
   （`sdk_root` 非空时以配置文件为准，环境变量只在配置留空时生效）。
3. **现场另存配置**：把 `robot_config.yaml` 复制到仓库外，改好 `sdk_root`
   后用 `--robot-config <你的副本.yaml>` 启动，仓库原文件保持不变。

> 说明：`sdk_root` 既可填绝对路径，也可填相对路径——相对路径以
> `--robot-config` 所在目录为基准解析。mock 配置（`robot_mock_config.yaml`）
> 不需要 SDK，`sdk_root` 留空即可。

⚠️ **安全提醒**：双层 dry_run，真机执行前两层都必须为 `false`：
- `runtime.dry_run`（sync_client 层）：action 不下发到硬件适配器
- `hardware.config.dry_run`（硬件层）：`send_action` 只打印不执行

`mode_manager.enable_on_connect: true`（默认）会在连接时执行上使能时序（阻塞数
秒），并按 `mode_manager.mode` 进入工作模式：默认 `autonomous`（上使能 + 自主
模式，`inference_teleop_mode=1`，云端动作/遥操可执行）；`operation` 则为摇操
模式（`inference_teleop_mode=0`）。真机接入前确认现场控制权归属；不需要自动
使能时置 `enable_on_connect: false`（只读状态）。测试人员远离工作空间，急停可
随时拍下。底盘动作前确认四周无障碍。

## 1. 启动机器人主程序（cloudroboclient 统一入口）

**方式 A：云端证书 bundle（正式接入 Cloudrobo 平台）**

```bash
python -m cloudrobo_r2c.cloudroboclient \
    --robot-config examples/lingloong/config/robot_config.yaml \
    --bundle       config/cert_xxx.zip
```

**方式 B：本地 YAML（无 bundle，局域网联调）**

```bash
python -m cloudrobo_r2c.cloudroboclient \
    --robot-config examples/lingloong/config/robot_config.yaml
```

**Mock 仿真（无硬件）**：把 `--robot-config` 换成
`examples/lingloong/config/robot_mock_config.yaml`（entry point
`lingloong_mock`；观测/动作进程内闭环，关节/末端按限速平滑逼近）。

| 参数 | 说明 |
|---|---|
| `--robot-config` | 机器人配置（runtime + hardware + 映射） |
| `--bundle` | 主 session 云端证书；缺省回退 `--client-config` |
| `--client-config` | 无 bundle 时的 YAML（project_id/device_id/endpoints/mode） |
| `--duration` | 可选，N 秒后自动退出（0 = 一直运行） |
| `--record` | 可选，录制 observation（.pkl） |

## 2. 键盘命令（keyboard_control.keymap，真机配置）

| 键 | 命令 | 说明 |
|---|---|---|
| `h` | `go_home` | 20 关节回 home_pose + 底盘停车（阻塞 ~2s） |
| `b` | `chassis_stop` | 底盘停车（base_vel 目标清零） |
| `u` / `j` | `robot_enable_up` / `robot_enable_down` | 上/下使能（UDP 4141，阻塞数秒） |
| `n` / `t` | `robot_normal_mode` / `robot_retract_mode` | 普通 / 收拢模式 |
| 空格 / `q` | 内置 | 暂停恢复 / 优雅退出 |

## 3. 联调验证

```bash
# 终端 2：订阅观测，确认状态上行（20 关节名 + 末端位姿 + 夹爪 + extensions.chassis）
python examples/observation_subscriber.py

# 相机控制面（能力/命令/续签）——listener auto 模式已内置相机 proto：
# camera_capability → CameraCapabilityReport、token_renew_request →
# TokenRenewRequest、job/command → 按 command 取值区分 CameraCommand 与 CommandMessage
python -m cloudrobo_r2c.tools.custom_topic_listener \
    --project-id r2c --device-id local --endpoints '' --mode peer \
    --topic-name '{project_id}/{device_id}/device/camera_capability' --timeout 60

# 终端 3：云适配器（订阅观测 → round-robin 回发 ≥3 个安全动作）
python examples/lingloong/cloud_adapter.py --control-mode seq6        # 6 组往返序列（默认）
python examples/lingloong/cloud_adapter.py --control-mode joint      # 关节+夹爪
python examples/lingloong/cloud_adapter.py --control-mode cartesian  # 末端位姿（观测基准 ±2cm 微动）
python examples/lingloong/cloud_adapter.py --control-mode chassis    # 底盘扩展通道（默认只发停车帧）
python examples/lingloong/cloud_adapter.py --control-mode chassis --chassis-vx 0.1  # 现场确认后匀速
```

推荐顺序：

1. 先跑 mock 配置 + 观测订阅 → 确认上行字段/关节名对齐
2. 加跑云适配器 seq6/joint 模式（mock 下动作推进仿真状态，可观测闭环）
3. 真机：`dry_run` 双层 `true` 跑通链路 → 日志比对观测与动作
4. 确认无误后双层 `dry_run: false`，**急停值守**下小步骤验证真机动作

`seq6` 模式说明：6 组动作往返循环——关节 A→B→C、末端 C→B→A、末端 A→B→C、
关节 C→B→A；**关节组基准取「末端动作执行后采集的实际关节」**（20 关节，含腰部
4 轴与头部 2 轴），保证末端 A/C 与关节 A/C 为同一状态；末端组为观测当前末端
±Δ（z ±2cm、yaw ±0.03 rad，含 left_ee/right_ee/waist_ee）；夹爪随 A/B/C 组同步
开合：**A=1 张开、B=0.5 半闭、C=0 闭合**；**腰部末端横滚（waist_ee roll）恒为 0**。
`hardware.config.home_pose`（同样 20 关节含腰/头，关节角）用于标定偏差对照与
采集失败时兜底；home_pose 默认读取 repo 根 `config/robot_config.yaml`（现场值），
可用 `--home-config` 指定。

启动时先执行**标定阶段**：单独下发 3 个末端动作 A→B→C，并采集每个动作执行后
观测到的实际关节角（作为关节 A/B/C 的目标），保证「末端 A ↔ 关节 A、末端 C ↔
关节 C」是同一状态，随后进入 12 步循环。

## 3.1 SEER 站点导航（可选）

灵龙包自带 `NavigationState` proto（`proto/navigation_state.proto`，不进 r2c
官方 proto），状态发布到 `{pid}/{did}/state/navigation_states`。

```bash
# 单站（LM1）；goal_id 由云端生成，不使用 action timestamp
python examples/lingloong/cloud_adapter.py --control-mode nav --nav-station LM1

# 多点固定路径（第一站必须是当前站）
python examples/lingloong/cloud_adapter.py --control-mode nav --nav-route LM4,LM7,LM1
```

- 下行仍走 `action.extensions`：`nav_goal` / `nav_route` / `nav_goal_id` /
  `nav_command`（`cancel|pause|resume` 必须带同一个 `nav_goal_id`）。
- `robot_config.yaml` 的 `hardware.config.nav` 默认 `execute: false`，只允许
  1100/1301 只读；现场确认后显式改为 `true` 才允许 3051/3066/3001/3002/3003。
- `nav.map_md5` 必须与 1100 的 `current_map_md5` 一致，否则预检拒绝。
- 遥操开始会先 3003 取消导航并等待停稳；确认停稳后才接受遥操帧。
- 导航期间普通上身动作帧可继续下发，但 `base_vel`/底盘速度不能与 SEER 导航
  同时生效（底盘运动权单 owner）。

## 4. 能力与通道速查

| 能力 | 上行（观测） | 下行（动作键） |
|---|---|---|
| 关节（20） | `joint_states.position/velocity/torque`（q/dq/tau；腰/头速度力矩 SDK 不提供，填 0） | `left_joints`/`right_joints`(7)、`waist_joints`(4)、`head_joints`(2)（mode=0） |
| 末端位姿 | `end_effector_poses`（left_ee/right_ee/waist_ee，xyzrpy 6 维原样） | `left_eef`/`right_eef`/`waist_eef`（6 维 xyzrpy，mode=1） |
| 夹爪 | `end_effector_states.position`（0~1，0 闭 1 开） | `left_gripper`/`right_gripper`（0~1） |
| 底盘速度 | `extensions.chassis`（FLOAT32×3：vx、w、battery 0~1） | `extensions.chassis_vel`（FLOAT32×2：vx、w；未携带时速度目标保持） |
| 模式/使能 | — | 键盘/命令：`go_home`、`chassis_stop`、`robot_enable_up` 等 |
| `state/current` | `get_runtime` 组帧（关节/末端位姿/夹爪），**本地 30Hz**；上云由 forwarder 的 `sample_min_interval_s`（0.5s → 2Hz）降频。关节角/角速度单位为**度**（deg、deg/s；观测仍按 SDK 原生弧度） | — |

### state/current 发布与相机推流

- **状态高频本地、低频上云**：`hardware.topics."{pid}/{did}/state/current"` 绑定
  `rate_hz: 30`（本地主 session 30Hz），`forwarder_config.yaml` 的
  `state/current` 路由 `sample_min_interval_s: 0.5` 把上云频率降到 ~2Hz；
  云端看到的频率与既有链路一致。
- **相机推流方向**：`device/camera_capability`（相机能力上报）与
  `device/token_renew_request`（JWT 续签请求）均为**设备→云上行**，forwarder
  路由必须是 `main → forwarder_session`。若写反（`forwarder_session → main`），
  日志会出现 `no frames received on .../device/camera_capability`，云端收不到
  能力、不下发 `CAMERA_START`，推流无法启动。
- **相机帧源（真机）**：适配器通过 `hardware.config.cameras` 使用 SDK
  `CameraUdpPullClient` 从 LCAM UDP bridge（`192.168.1.12:16001`）拉 head/left/
  right 三路 JPEG。机器人为 ROS2 相机时，用 `tools/lcam_ros2_bridge.py`
  （系统 python3 + rclpy，`source /opt/ros/humble/setup.bash`）把
  `/camera/*/image_raw/compressed` 转成 LCAM UDP 协议，再以 systemd 用户服务
  `lcam-bridge` 常驻；适配器 venv 无需安装 rclpy。`camera_streaming` 段的
  `camera_device_map` / `camera_source_map` 用 front/left_wrist/right_wrist，
  `camera_overrides` 的推流分辨率上限为 640x480，按源帧比例等比缩小、不拉伸：
  head 960x720 → 640x480，left/right 960x540 → 640x360。推流缩放不改观测
  分辨率（观测 `images.color.*` 仍为相机原始 960x720 / 960x540）。
  **监听地址**：`lcam_ros2_bridge.py` 默认只绑定回环 `127.0.0.1`（相机帧无鉴权，
  默认不外露）。若 bridge 与适配器不在同一台机器（例如 bridge 在
  `192.168.1.12`、适配器在本体），需显式 `--bind <bridge 本机网卡 IP>`，并把
  `hardware.config.cameras.host` 指到 bridge 的地址。
- **观测图像与深度**：`get_observation` 把三路彩色帧以顶层键 `head/left/right`
  并入观测，`device_to_r2c` 的 `images.color.*` 规则经 `ndarray_to_jpeg` 编码；
  头部深度由 `tools/depth_ros2_bridge.py`（系统 python3 + rclpy）订阅
  `/camera/head/depth/image_raw`（16UC1），zlib 分片 UDP 发到
  `hardware.config.depth.port`（默认 16002），适配器重组为 `uint16 ndarray`
  写入 `depth_head`，经 `ndarray_to_png` 编码为 16 位 PNG 写入
  `images.depth.head`。实测观测约 720KB/帧（彩色 3 路 + 深度）。
  适配器侧深度接收默认只绑定 `127.0.0.1`（`hardware.config.depth.bind`），
  深度桥与适配器需同机；跨机时把 `depth.bind` 设为对端可达的本机网卡 IP。
- **能力周期重发**：`camera_streaming.capability_republish_interval_s`（默认 30s）
  让 `device/camera_capability` 定期重发——转发链路没有 retained 语义，云端订阅
  若晚于首次上报建立，只能靠后续重发拿到相机列表（云端 cameras 为空时优先
  检查该值是否 >0 以及 forwarder 的 camera_capability 统计是否递增）。
- **codec 必须与实际推流一致**：`camera_streaming.codec`（默认 `vp8`，与 Python
  LiveKit SDK 的实际编码一致）。云端按 capability 的 codec 选择订阅编码，
  若报 `h264` 而实际推 VP8，SFU 日志会出现 `subscribed_codecs="vp8:[Low=false,
  Medium=false, High=false]"`、云端拿不到帧并在约 10 秒后判定启动失败。
- **capability 的 device_id**：bundle 模式下 `cloudroboclient` 用平台
  `robot_id`（bundle `device_info.json`）覆盖能力上报的 `device_id`；主 session
  的本地占位（如 `local`）不会被上报，否则云端无法把相机能力归到该机器人、
  界面显示 cameras 为空。

注意：

- 关节组与末端组**互斥**（灵龙控制帧 mode=0/1 单选），混发会被拒绝。
- 关节组按 `joint_states.names` 匹配（`source_name_ref`），单臂动作只覆盖对应组，
  其余组保持上帧目标（灵龙控制帧全量下发，未写组沿用 SDK `ctrl` 当前值）。
- `config.relative: true` 时动作组按叠加（增量）解析，默认全量覆盖。
- 底盘速度目标在适配器内部**保持**；停车用 `chassis_stop` / `go_home` /
  显式 `chassis_vel=[0,0]`。固定底盘场景设 `chassis.enabled: false`（速度
  恒置零且不连底盘 TCP，等价于灵龙 README 的 `chassis_tcp_on_send=False`）。
- SDK 发送端按 URDF 限位（各收紧 5°）自动钳制关节/夹爪目标；`home_pose`
  与预制位姿已取限位内安全值，现场标定后替换。

## 5. 遥操（VR）下发

配置 `teleop_to_device` 段后（本示例已含），`sync_client` 会订阅
`{project_id}/{device_id}/teleop/actions`：

- **会话门控**：`start/pause/resume/finish` 命令帧控制遥操会话；RUNNING 期间
  不消费 `inference/actions`；动作帧必须携带匹配的 `session_id`。
- **动作帧映射**（`teleop_to_device.mappings`，语法同 `r2c_to_device`）：
  `end_effector_poses.<left|right>.pose` → `left_eef`/`right_eef`；
  `end_effector_states.<left|right>.position` → `left_gripper`/`right_gripper`。
- **位姿维度**：遥操位姿为 `[x,y,z,qx,qy,qz,qw]` 7 维，适配器自动转为灵龙
  控制帧需要的 `xyzrpy` 6 维（ZYX 欧拉角，弧度）。
- **单侧安全**：只出现一只手时另一手保持上帧目标（`required: false` 跳过缺失侧）。
- **命令帧不下发**：`teleop_command` 字段只用于会话门控，适配器剥离后不驱动硬件。

真机验证建议：`dry_run` 双层保持 `true` 时日志只打印
`[TELEOP][DRY_RUN] would send: [...]`；确认映射与安全后逐层关闭。

## 6. 常见问题

| 现象 | 排查 |
|---|---|
| `cannot import linglong_h_sdk` | 核对 `config.sdk_root` 或环境变量 `LINGLOONG_SDK_ROOT` 指向交付根目录（其下有 `linglong_h_sdk/`），并安装其依赖 numpy/PyYAML |
| 观测全 0 / state UDP 超时告警 | 核对本体 IP 与状态口 3333 回包（灵龙 README 的 `read_state.py` 可单验） |
| 电量为 NaN | 底盘 19204 状态链路异常；不影响其余观测 |
| 上使能卡住数秒 | `RobotModeManager` 时序即如此（4s@50Hz + 1s）；避免在动作进行中触发 |
| 底盘不动但机械臂在动 | `chassis.tcp_on_send` 或底盘 TCP 19205 链路；`chassis.enabled=false` 时速度恒零 |
| mock 下动作不生效 | 确认 `runtime.dry_run: false`（mock 需动作推进仿真状态） |
