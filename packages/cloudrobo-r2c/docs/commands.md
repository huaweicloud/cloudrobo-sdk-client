# CLI 命令参考

cloudrobo-r2c 通过 `cloudrobo r2c` 命令组提供以下子命令。

> **注意**：以下命令中的配置文件路径均为相对路径。源码开发时在 `packages/cloudrobo-r2c/` 目录下执行；通过 pip/PyPI 安装后，当前目录找不到时会自动回退到已安装包内的 `config/` 目录。需要修改预置配置时，用 [`r2c export-config`](#r2c-export-config) 导出可编辑副本，不要直接编辑安装目录。

## r2c export-config

把随包分发的预置 `config/` 目录复制到本地，便于修改。PyPI 安装后无需手动去 `site-packages` 找文件。

```bash
cloudrobo r2c export-config [--dest DIR] [--force] [--list]
```

| 选项 | 默认值 | 说明 |
|------|--------|------|
| `--dest` | config | 导出目标目录（不存在会自动创建，支持多级路径） |
| `--force` | 关闭 | 目标目录已存在时覆盖（先删除目标目录再复制） |
| `--list` | 关闭 | 仅列出包内预置配置文件与来源路径，不复制任何文件 |

**示例**：

```bash
# 1) 列出包内预置配置（不落盘）
cloudrobo r2c export-config --list

# 2) 导出到 ./config（默认）
cloudrobo r2c export-config

# 3) 导出到自定义目录
cloudrobo r2c export-config --dest ~/my-robot/config

# 4) 目标已存在、需要覆盖已修改的配置时，显式加 --force
cloudrobo r2c export-config --force
```

成功后会打印来源路径、目标绝对路径与文件数，例如：

```text
已导出 56 个文件: /usr/lib/python3.10/site-packages/cloudrobo_r2c/config -> /home/user/work/config
提示: 修改该目录下的配置即可生效（当前工作目录优先于包内配置）。
```

**行为说明**：

- **整目录复制**：保留 `genisom/l1/`、`simulation/`、`cloud/`、`dummy/`、`test_dummy/`、`images/` 等子目录与文件内容，配置中的相对引用（如 `../images/wrist_sample.png`）导出后依然有效；请不要只拷单个 yaml。
- **默认不覆盖**：目标已存在时报错退出（提示加 `--force`），避免冲掉已修改的配置；`--force` 会先删除目标目录再复制。目标是一个已存在的文件时会被直接拒绝。
- **导出副本优先生效**：`r2c client` 解析配置路径时“当前工作目录优先于包内配置”，修改 `./config/...` 即生效；删除导出目录即回退到包内预置配置。
- **升级不会自动更新副本**：升级 `hw-cloudrobo-r2c` 后包内预置配置可能新增/变更，已导出的副本保持不变。需要对比时导出到新目录再 diff：

  ```bash
  cloudrobo r2c export-config --dest config-new
  diff -r config config-new
  ```

- **不要直接编辑安装目录**（`site-packages/cloudrobo_r2c/config/`）：升级/卸载会丢失改动，多虚拟环境相互干扰，还可能没有写权限。

**不导出也可以**（只读场景）：直接引用包内预置配置，任意工作目录均可。

```bash
cloudrobo r2c client --robot-config config/robot_dummy_config.yaml
```

配置路径解析顺序：绝对路径 → 当前工作目录 → 已安装包内 `config/`（依次尝试：原路径、去掉开头 `config/` 的路径、文件名兜底）。

> **版本说明**：已发布的 `hw-cloudrobo-r2c` ≤ 0.3.0 在解析**带 `config/` 前缀的子目录配置**（如 `config/simulation/robot_ur5e_simulation_config.yaml`）时会报找不到文件，`config/test_dummy/robot_dummy_config.yaml` 还会静默命中根目录同名文件。该缺陷已在仓库修复，需升级到包含修复的版本；临时绕行方式：根目录配置去掉前缀（`--robot-config robot_dummy_config.yaml`），子目录配置使用绝对路径或先 `export-config` 导出。

## r2c client

启动 R2C 客户端（长运行进程）。

```bash
cloudrobo r2c client [OPTIONS]
```

**常用选项**（透传到底层 argparse）：

| 选项 | 默认值 | 说明 |
|------|--------|------|
| `--bundle` | - | 平台证书 bundle zip/目录路径（推荐） |
| `--client-config` | config/client_config.yaml | R2C 客户端配置 YAML |
| `--forwarder-config` | - | 数据面转发配置；仅在同时提供 `--bundle` 时启用 |
| `--robot-config` | config/robot_dummy_config.yaml | 机器人硬件/映射配置 |
| `--project-id` | r2c | 项目 ID |
| `--device-id` | local | 设备 ID |
| `--client-id` | - | 客户端 ID |
| `--endpoints` | - | Zenoh 端点（逗号分隔） |
| `--mode` | 取 YAML（缺省 peer） | 连接模式（peer/client）；显式指定后不再按 YAML/回退逻辑处理 |
| `--endpoint-role` | 取 YAML（缺省 connect） | Zenoh 端点角色（connect/listen） |
| `--hardware-class` | - | 自定义 `IRobotHardwareAdapter` 类路径（`pkg.mod.Class`） |
| `--translator-class` | - | 自定义 `IDeviceTranslator` 类路径（`pkg.mod.Class`）；须实现 `device_to_r2c` / `r2c_to_device`，如需遥操再覆盖 `teleop_to_device`（默认不实现即报告不可遥操） |
| `--private-key-password` | - | 加密 `server_key.pem` 的密码（避免写入 shell 历史） |
| `--private-key-password-env` | - | 从指定环境变量读取私钥密码 |
| `--prompt-password` | 关闭 | 需要密码时交互式提示 |
| `--no-prompt-password` | 关闭 | 需要密码时直接失败，不提示 |
| `--duration` | 0 | 运行时长（秒，0=永久） |
| `--log-level` | INFO | 日志级别（DEBUG/INFO/WARNING/...） |
| `--log-file` | - | 轮转日志文件路径（100 MB × 5） |
| `--record` | - | 录制观测数据到 `.pkl` |

> 连接回退：当 `--mode` 与 `--endpoint-role` 均未显式指定时，若默认连接失败，会以 `mode=peer, endpoint_role=listen` 重试一次。

## 配置能力

### 心跳（`runtime.heartbeat`）

```yaml
runtime:
  heartbeat:
    enabled: true            # 缺省开启
    interval_ms: 500         # 发布周期
    jitter_ms: 50            # 抖动
    status: ONLINE
    mode: AUTO               # AUTO / CONTROLLED / ASSISTED
    battery_percentage: 85   # 可选；不配置时心跳帧不含 battery 字段
```

运行期可通过 `R2CSession.set_heartbeat_mode()` 切换模式。

### 自定义 Topic（`hardware.topics`）

```yaml
hardware:
  topics:
    "{project_id}/{device_id}/state/current":
      proto: "cloudrobo_r2c.common.models:RunTimeMessage"
      direction: "publish"        # publish / subscribe
      rate_hz: 2
      collector: "get_runtime"    # publish：适配器方法名
      # on_message: "on_message"  # subscribe：适配器回调方法名
```

Topic 名称支持 `{project_id}` / `{device_id}` / `{client_id}` 占位符。

### 事件（EventManager）

适配器内部通过单例 `cloudrobo_r2c.client.event_manager.event_manager.publish(event_dict)` 上报告警事件；实际发布限频 2Hz，超频事件进入内存缓存并按 FIFO 补发。

### 运行模式（`runtime.mode_control`）

```yaml
runtime:
  mode_control:
    teleop_enter_cb: on_teleop_enter
    teleop_exit_cb: on_teleop_exit
    assist_enter_cb: on_assist_enter
    assist_exit_cb: on_assist_exit
```

云端 `job/command` 下发 `teleop_enter` / `teleop_exit` / `assist_enter` / `assist_exit` 后，模式立即切换并由心跳上报；`*_cb` 的值是硬件适配器上的方法名（未配置的回调会被跳过，模式仍会切换）。

### 相机推流（`camera_streaming`）

参考 `config/robot_dummy_realcam_config.yaml`：

```yaml
camera_streaming:
  enabled: true
  camera_device_map:
    front: "front"             # 相机方位 → hardware.config.image_specs 的帧源 key
    wrist: "wrist"
  default_width: 640
  default_height: 480
  default_fps: 20
  max_bitrate: 300000            # int32, <= 2147483647
  max_framerate: 20
  connect_timeout: 5.0
  first_frame_timeout_s: 5.0      # 首帧就绪后才上报 CAMERA_START success；0 关闭
  start_connect_attempts: 2       # 首次启动最多连接次数（含 SFU 凭据轮换）
  start_retry_backoff_s: 1.0
  start_total_timeout_s: 20.0
  dynacast: true
  jwt_renewal_min_window: 60
  auto_stop_on_no_viewer: true
  rtc_stats_report_enabled: true
  rtc_stats_report_interval_s: 5.0 # 每路视频实测码率采样/上报周期
  # 断连自愈（wss 永久断连后自动用最新 url/token 重建连接）
  reconnect_enabled: true
  reconnect_grace_s: 1.0              # 等待 LiveKit 内建重连收尾的宽限期
  reconnect_initial_backoff_s: 1.0
  reconnect_max_backoff_s: 30.0
  reconnect_credential_timeout_s: 5.0 # 等待 RTC_TOKEN_RENEW 返回新 url/token
  reconnect_max_duration_s: 0         # 0 = 持续重试直到成功 / STOP / 清理
```

帧源支持 `realsense` / `source`（V4L2）/ `video` / `file` / `h`+`w`+`c`（随机图）。云端下发 `CAMERA_START` 后开始推流，能力信息上报到 `device/camera_capability`。

推流期间，SDK 周期读取 LiveKit outbound RTP 的累计 `bytes_sent`，按相邻采样差值计算每路相机的实测码率，并发布到 `{project_id}/{robot_id}/device/rtc_stats`。首次采样只建立字节基线，后续消息中的 `measured=true` 表示码率已由实际发送字节计算得出。

**断连与 URL 轮换处理：**

- 服务端可能在每次 `CAMERA_START` 或 `RTC_TOKEN_RENEW` 中下发不同的接入 `url`（LiveKit 节点轮换）；SDK 始终把最新 `url`/`token`/`room` 缓存为后续连接凭据。
- 首次 `CAMERA_START` 连接失败时，SDK 会按 `start_connect_attempts` 重试；重试前发送 `token_renew_request`，跨 SFU 时服务端必须在 `RTC_TOKEN_RENEW` 中返回完整的新 `url`/`token`/`room`。
- **短时断连**：先由 LiveKit 内建重连处理（复用建连时的 URL）；成功则自动重发布 Track 并清除告警。
- **永久断连**（内建重连最终失败）：宽限期后进入应用层自愈——先用缓存中的最新凭据重连；失败则通过 `device/token_renew_request` 请求续签，等待 `RTC_TOKEN_RENEW` 返回轮换后的 `url`+`token` 并立即重试；按指数退避持续尝试，直至成功 / `CAMERA_STOP` / 新的 `CAMERA_START` / 清理。
- 推流健康期间收到的新 URL 只更新缓存，不中断当前连接；下次重连时使用最新 URL。
- LiveKit `disconnected` 事件只提供 `DisconnectReason` 枚举。SDK 按真实原因上报同名告警（如 `DUPLICATE_IDENTITY`、`SERVER_SHUTDOWN`、`PARTICIPANT_REMOVED`、`ROOM_DELETED`、`CONNECTION_TIMEOUT`、`MEDIA_FAILURE`）；未知原因回退为 `WSS_CONNECT_FAILED`。
- `PARTICIPANT_REMOVED` 仅表示服务端调用了 RemoveParticipant，不等价于码率超限，因此上报 `PARTICIPANT_REMOVED` 告警；只有上游明确提供 `BITRATE_EXCEEDED` 真实原因时才上报码率超限。
- 被服务端移除（`PARTICIPANT_REMOVED`）**不会**自动重连，等待服务端重新下发 `CAMERA_START`。

### 数据面转发（`--forwarder-config`）

参考 `config/forwarder_config.yaml`：

```yaml
forwarder_session:
  mode: "client"

topic_defaults:
  sample_min_interval_s: 0.5
  cache_size: 20

routes:
  - from: "{project_id}/{device_id}/inference/observations"
    to: "{project_id}/{device_id}/inference/observations"
    from_session: "main"
    to_session: "forwarder_session"
    proto: "cloudrobo_r2c.common.models:Observations"
    cache_size: 0
    sample_min_interval_s: 0.1
```

仅在同时提供 `--bundle` 与 `--forwarder-config` 时启用；否则退化为纯本地主链路。

## 其他入口

```bash
# 配置格式迁移工具
python -m cloudrobo_r2c.r2c_config_migrator old_config.json -o new_config.yaml

# 自定义 topic 发布/订阅/监听工具
python -m cloudrobo_r2c.tools.custom_topic_publisher --help
python -m cloudrobo_r2c.tools.custom_topic_subscriber --help
python -m cloudrobo_r2c.tools.custom_topic_listener --help
```
