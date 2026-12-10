# 智身科技钢镚 L1 接入指南

L1 适配器运行在 Ubuntu 上位机上，通过 UDP 读取机器人关节状态。视觉导航配置会将前摄图像与里程计、惯性测量单元（IMU）数据配对，供 CloudRobo Track Flash 使用。以下步骤使用 Ubuntu 22.04（x86-64）和 Python 3.12。

首次使用可从[本地模拟](#指定本机-zenoh-端点启动模拟-l1)开始。拿到设备接入 ZIP 后，可先让模拟 L1 上线，再切到[真机只读](#真机-l1-空运行)。

| 要完成的任务 | 操作入口 |
| --- | --- |
| 本机验证真机关节上报和 R2C 回包 | [本地双向通信验证](#本地双向通信验证) |
| 云端 VLN 推理、航点预览和现场执行 | [CloudRobo 视觉导航](#cloudrobo-视觉导航) |
| 用已签动作清单联调或验证单次站立技能 | [云端姿态联调](#云端姿态联调) |

## 机器人配置

按要验证的场景选择 YAML，确保 R2C 加载对应的模拟、真机或专项适配器。

型号配置位于 `packages/cloudrobo-r2c/src/cloudrobo_r2c/config/genisom/l1/`。选用对应的 YAML 文件，其中的 `hardware.type` 决定 R2C 加载哪个适配器。

| `hardware.type` | 配置文件 | 用途 |
| --- | --- | --- |
| `genisom_l1` | `genisom_l1.yaml` | 真机 UDP 遥测，默认只读 |
| `genisom_l1` | `genisom_l1_sim.yaml` | 软件模拟 L1，可以在本机验证观测与动作回包 |
| `genisom_l1_vln` | `genisom_l1_vln.yaml` | 上报前摄、里程计和 IMU 数据，接入视觉导航 |
| `genisom_l1_safety` | `genisom_l1_safety.yaml` | 使用现场签认的动作清单进行联调 |
| `genisom_l1_stand` | `genisom_l1_stand.yaml` | 接入 CloudRobo 单次站立技能 |

四个实机配置均默认启用空运行（`runtime.dry_run: true`），并关闭硬件动作开关（`hardware.config.allow_motion: false`）。

## 安装

准备一个可以运行 L1 适配器、R2C 端侧客户端和云侧示例的 Python 环境。

在仓库根目录创建 Python 3.12 虚拟环境并安装运行组件。以下命令都从仓库根目录执行。每开一个终端先执行 `source .venv/bin/activate`。

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev-editable.txt
python -m pip install -e 'packages/cloudrobo-r2c[client,cloud-adapter]'
cloudrobo r2c client --help
```

能看到 `cloudrobo r2c client` 的参数帮助后，即可继续用下面的示例启动。

## R2C CLI 示例

下面的示例通过 `--robot-config` 选择 L1 的模拟或真机配置。连接参数和通用示例见 [R2C CLI 示例](../../../docs/examples.md#cli-示例)。

### 指定本机 Zenoh 端点，启动模拟 L1

用软件模拟 L1，确认无需硬件或云端账号也能启动端侧客户端、生成并录制关节观测。

使用 `genisom_l1_sim.yaml` 启动模拟后端。客户端以 `peer/listen` 在本机监听，测试端连接同一端点即可，无需另外启动 Zenoh 路由器或准备证书。

```sh
L1_CONFIG_DIR="$PWD/packages/cloudrobo-r2c/src/cloudrobo_r2c/config/genisom/l1"

cloudrobo r2c client \
  --client-config '' \
  --project-id l1-local-lab --device-id l1-sim \
  --mode peer --endpoint-role listen --endpoints tcp/127.0.0.1:17447 \
  --robot-config "$L1_CONFIG_DIR/genisom_l1_sim.yaml" \
  --record "./l1-sim-$(date +%Y%m%d-%H%M%S).r2cr" --duration 15
```

`--client-config ''` 让客户端直接使用命令行给出的项目、设备和连接参数。模拟后端生成 12 路关节观测，运行 15 秒后应显示 `Recording saved: N frames`，其中 `N > 0`。只有端侧进程运行时，等待动作超时后会重新发布观测。

#### 验证模拟端侧与云侧回包

确认模拟 L1 的观测能到达云侧，且云侧动作能按同一观测 ID 返回端侧。

如果手动另起一个进程扮演云侧，让它以 `peer/connect` 连接 `tcp/127.0.0.1:17447`，使用同一组 `project_id=l1-local-lab`、`device_id=l1-sim` 和不同的 `client_id`。端侧用 `--duration 0` 保持运行。云侧收到观测后，使用同一个观测 ID 回发动作。

也可以单独运行下面的一键回环。它会自行启动模拟端侧和使用模拟策略的云侧适配器，验证观测、动作回包和超时归零。通过时会打印 `PASS R2C 0.2.8 cloud model via loopback to the simulated L1`。

```sh
python -m cloudrobo_r2c.robots.genisom.l1.loopback_r2c --sim-cloud-model --timeout-s 20
```

### 连接 L1 真机并验证本机只读观测

先确认上位机能从真机收到 12 路关节反馈，再确认这些反馈能通过 R2C 送到本机订阅端。两步都保持本体静止。

#### 检查本体连通性

确认上位机走正确的网络接口，且 L1 适配器能直接读到真机关节状态。

给机器人上电，让 Ubuntu 上位机连接机器人提供的无线热点。把 `<ROBOT_HOST>` 替换成机器人在该网络上的地址，然后检查路由、UDP 端口和状态回读。

```sh
export GENISOM_L1_HOST="<ROBOT_HOST>"
ip route get "$GENISOM_L1_HOST"
ss -H -lunp 'sport = :8080'
genisom-l1 --summary status --samples 4
```

路由应指向机器人所在的无线网络，启动客户端前端口检查应无输出。状态命令应显示 `connected=True` 和 `joints=12`。

#### 验证本机只读回环

确认刚读到的真机反馈能映射成 R2C 观测，经本机 Zenoh 到达订阅端。

等状态命令退出后，运行只读回环，确认真机观测能到达本机 R2C 订阅端。

```sh
python -m cloudrobo_r2c.robots.genisom.l1.loopback_r2c \
  --native-telemetry --timeout-s 20
```

两条 `PASS native sample` 应具有递增的观测 ID，并显示 `joints=12`、`armed=false` 和 `allow_motion=false`。

若提示 `Address already in use`，先退出占用 `8080/UDP` 的上一轮 R2C 会话或原厂 SDK 程序。若提示 `No L1 feedback within 5 s`，检查机器人实际 IP、路由和接收端口后，再运行状态命令。使用有线连接时，先按现场网段配置接口，再用 `ip route get` 确认走有线网卡。YAML 中的 `send_port` 指机器人监听端口，`recv_port` 指上位机接收端口。只有机器人会向新端口回传时才修改 `recv_port`。

### 本地双向通信验证

在上线 CloudRobo 前，用上位机上的两个进程分开验证 R2C 的两个方向。终端 B 运行连着真机的端侧客户端，终端 A 扮演云侧。两端通过本机 Zenoh 通信，本体全程保持静止。

#### 验证观测上行

确认真机的 12 路关节数据从端侧发布后，能被独立的 R2C 进程订阅。

完成真机只读检查后，在同一台上位机开两个终端。都进入仓库根目录并激活虚拟环境。先在终端 A 监听观测，再在终端 B 启动真机端侧。

```sh
# 终端 A
python packages/cloudrobo-r2c/examples/observation_subscriber.py \
  --project-id l1-local-lab --device-id l1-review --client-id obs-sub \
  --mode peer --endpoint-role listen --endpoints tcp/127.0.0.1:17447
```

```sh
# 终端 B
export GENISOM_L1_HOST="<ROBOT_HOST>"
L1_CONFIG_DIR="$PWD/packages/cloudrobo-r2c/src/cloudrobo_r2c/config/genisom/l1"

cloudrobo r2c client --client-config '' \
  --project-id l1-local-lab --device-id l1-review --client-id l1-edge \
  --mode peer --endpoint-role connect --endpoints tcp/127.0.0.1:17447 \
  --robot-config "$L1_CONFIG_DIR/genisom_l1_safety.yaml" --log-level DEBUG --duration 90
```

终端 A 应收到 ID 递增的观测，每帧有 12 路关节。

#### 验证测试回包下行

确认终端 A 能针对收到的观测回包，且终端 B 能按同一个观测 ID 收到。这里使用 `DEMO-A/B/C` 测试标记验证双向通信。

停止两端后，用下面的命令替换终端 A，等它打印 `subscribing` 再重跑终端 B。确认同一设备只有这一个动作发布端。

```sh
# 终端 A · 回发三条测试标记
python packages/cloudrobo-r2c/examples/genisom/l1/genisom_l1_cloud_adapter.py \
  --mode dry-run --exclusive-session \
  --project-id l1-local-lab --device-id l1-review \
  --endpoint tcp/127.0.0.1:17447 --rounds 1 --duration 90
```

终端 A 应打印三条 `published` 和 `sequence_complete`，终端 B 的 DEBUG 动作接收记录应能对上三个观测 ID。三个标记均无硬件动作映射，本体保持静止。

### 使用设备证书 bundle 接入 CloudRobo

用设备接入 ZIP 建立平台连接，按需要选择模拟观测验证上线，或选择真机关节反馈验证空运行。

在 CloudRobo 控制台的「运行管理 → 机器人」选择测试实例，下载对应的设备接入 ZIP。将下面的路径替换成下载文件的路径，直接把 ZIP 传给 `--bundle`。Bundle 提供平台连接配置和设备身份，命令中可省去本地 Zenoh 端点、项目 ID 和设备 ID。私钥加密时，`--prompt-password` 会在终端提示输入口令。

```sh
L1_CONFIG_DIR="$PWD/packages/cloudrobo-r2c/src/cloudrobo_r2c/config/genisom/l1"
BUNDLE=/path/to/device.zip
```

#### 模拟 L1 上线

先用模拟关节观测验证设备证书能完成认证，且目标实例能显示在线。

让上位机访问 CloudRobo，用目标实例的真实设备接入包启动模拟后端。

```sh
cloudrobo r2c client \
  --bundle "$BUNDLE" --prompt-password \
  --robot-config "$L1_CONFIG_DIR/genisom_l1_sim.yaml" \
  --record "./l1-cloud-sim-$(date +%Y%m%d-%H%M%S).r2cr" --duration 60
```

客户端运行期间，在控制台确认该设备实例在线。正常退出后，核对 `Recording saved: N frames`，其中 `N > 0`。录制帧数用于确认端侧生成了观测，平台收到的观测可在对应的订阅端核对。

#### 真机 L1 空运行

验证实际 L1 的关节观测能沿端侧 R2C 链路上报，同时保持本体静止。

完成真机本地只读检查后，保持上位机同时可访问 L1 和 CloudRobo。结束上一轮模拟云端会话及本机只读回环，再用同一实例的 bundle 启动。沿用真机检查时设置的 `GENISOM_L1_HOST`。

```sh
cloudrobo r2c client \
  --bundle "$BUNDLE" --prompt-password \
  --robot-config "$L1_CONFIG_DIR/genisom_l1.yaml" \
  --record "./l1-native-$(date +%Y%m%d-%H%M%S).r2cr" --duration 60
```

确认终端显示 `Dry run: True`，本体保持静止，控制台对应实例在线。正常退出后保存真机关节观测。`--duration` 设为 `0` 可持续运行，用 `Ctrl+C` 正常退出并保存录制文件。

## 本地键盘操控

由现场人员在上位机上验证站立、方向和停移响应，适合排查本体动作和本地控制。

确认活动区域清空，设备急停可用，然后在前台终端启动键盘客户端。

```sh
GENISOM_L1_ENABLE_MOTION=1 GENISOM_L1_ENABLE_FULL_INPUT=1 \
  GENISOM_L1_ENABLE_ESTOP=1 genisom-l1-keyboard --native
```

直接运行 `genisom-l1-keyboard` 会连接模拟器。

看到 `KEYBOARD_READY` 后，`2` 站立，`w/s` 前后移动，`a/d` 左右平移，`q/e` 左右转，`c` 停移。确认本体停稳后用 `Ctrl+C` 退出。`1` 进入匍匐低姿。终端里的 `0` 用于静止低姿时请求失能，按提示确认支撑状态后才用 `y` 执行。

逐项核对单脉冲、方向和姿态时，可用 `python -m cloudrobo_r2c.robots.genisom.l1.loopback_r2c --help` 查看厂商联调入口迁移后的选项。以 `--native-` 开头的动作测试选项使用真机，按各入口的现场条件单独执行。

## CloudRobo 视觉导航

用云端视觉语言导航（VLN）模型根据前摄图像生成航点，先验证回包，再由现场人员决定是否跟踪轨迹。

L1 端侧将前摄图像和对齐的里程计位姿上传到云端，收到航点后用当前里程计计算底盘跟踪指令。`genisom-l1-vln cloud` 会调用同一个 R2C 端侧客户端，并加入 VLN 专用配置和观测、回包记录。

### 先验证云端推理回包

用空运行确认云端能接收前摄和位姿，端侧能按观测 ID 收到并解析模型航点。

准备运行中的 Track Flash 兼容模型服务、目标机器人实例的接入 ZIP、L1 的网络地址和前摄 RTSP 地址。先结束同一实例上正在运行的通用 R2C 客户端，再检查图像和位姿并启动空运行。下面以 Track Flash 的 `half_angle` 配置为例。

```sh
export GENISOM_L1_HOST="<ROBOT_HOST>"
export GENISOM_L1_RTSP_URL="<FRONT_CAMERA_RTSP_URL>"
genisom-l1-vln inspect --duration 12
BUNDLE=/path/to/device.zip
genisom-l1-vln cloud --bundle "$BUNDLE" \
  --follow-xy --yaw-encoding half_angle --duration 0
```

1. `inspect` 应报告有效 JPEG 和位姿。启动云端会话后，确认日志里有 `Dry run: True`，并在控制台确认机器人实例在线。
2. 打开该实例的「智能体调试」，选择运行中的 Track Flash 服务和「泛化技能」。发送 `/reset <导航描述>`，看到端侧复位回执后提交 `/infer`。[CloudRobo 智能体调试](https://support.huaweicloud.com/sdkreference-cloudrobo/cloudrobo_03_0005.html)
3. 打开启动时打印的本机记录页，按观测 ID 核对相机帧、位姿和回包航点。动作记录保存在 `actions.jsonl`，空运行的硬件分派应显示 `skipped_dry_run`，本体保持静止。需要换题时保留端侧进程，到下面的换题步骤。结束会话时按 `Ctrl+C`。

只核对收发时，可将控制台的技能最大推理步数设为 1。验证连续更新时，可按厂商示例设为 10。控制台推理步数、端侧 `--duration` 和现场确认后的 10 秒执行窗口分别生效。

#### 在空运行中换题

复用正在连接的端侧进程，为下一条导航指令准备新的模型会话。

在另一个终端把 `SESSION_DIR` 改为端侧打印的本机记录目录。看到记录页出现新模型会话并回到 `call_method=0` 后，再到控制台提交新的 `/reset`。

```sh
SESSION_DIR=/path/to/session
genisom-l1-vln reset-model --session "$SESSION_DIR"
```

#### 离线复盘指定观测

将某条观测对应的相机帧、位姿和动作回包一起查看，便于核对模型为什么给出这条轨迹。

在终端中设置这次会话的记录目录，将 `127` 替换成要看的观测 ID。运行后打开生成的 `review.html`。

```sh
SESSION_DIR=/path/to/session
genisom-l1-vln review --actions "$SESSION_DIR/actions.jsonl" --output review.html 127
```

### 现场确认后执行航点

验证本体能按现场确认的航点跟踪，并检查实际移动方向与停止反馈。

确认空运行中的轨迹方向与场景一致。现场测试时让 L1 已站稳、清空活动区并备好原厂急停。在上位机前台终端启动执行会话，按模型约定填写 `--yaw-encoding`。下面的 `--follow-xy` 模式跟踪平面位置，朝向只记录。

```sh
GENISOM_L1_ENABLE_MOTION=1 genisom-l1-vln cloud --bundle "$BUNDLE" \
  --execute --follow-xy --yaw-encoding half_angle --duration 0
```

在控制台重新发送导航任务并触发推理。端侧打印 `PATH id=...` 后，在上位机按 `g` 锁定当前候选轨迹，再按 `Enter` 确认。首次执行时核对 `TRACK id=...` 和实际移动方向。单次确认的 XY 跟随窗口最多 10 秒，可随时按 `c`、空格或 `Esc` 停止。

要对照单条轨迹的航向时，停稳并退出当前会话，去掉 `--follow-xy` 后重启，按模型约定选择 `half_angle` 或 `full_angle`。每次现场确认只授权当前锁定的一条 8 点轨迹。

### 对接自定义云端 VLN

把自定义模型接入同一条 R2C 链路，复用 L1 端侧的观测和航点接口。

自定义模型通过云侧适配器订阅 R2C `Observations`，把前摄图像（`images.color.front`，Track Flash 也可取 `images.color.image`）和 `localization.odom_pose` 映射到模型输入。模型输出须转换为端侧支持的 R2C `Actions`：

- `Actions.id` 对应生成该路径的观测 ID，使用当前 Unix 时间戳。
- 用 `extensions.vln_action` 传回 8 个观测时刻机器人坐标系下的航点。每个航点为 `[x, y, yaw_sin, yaw_cos]`，可传 8×4 或展开的 32 个数。也可按 Track Flash 兼容格式，用 `joint_states.names/position` 携带 `x0, y0, yaw_sin0, yaw_cos0` 至第 7 组字段。
- 云侧如需取消，发送 `extensions.genisom_l1_primitive=stop`。端侧会拒绝过期或找不到对应观测的轨迹。

先用同一空运行步骤确认自定义映射能按观测 ID 往返，再进入现场执行。

## 云端姿态联调

验证 CloudRobo 下发的姿态动作能由 L1 专用端侧配置识别，并在现场有明确授权时核对实际反馈。

### 已签动作清单空运行

确认云侧按签认清单发布的动作能到达端侧，清单和观测 ID 能对上，本体保持静止。

使用现场确认过的同一份 JSON 清单，填写本次 CloudRobo 实例的项目 ID 和设备 ID。停止同一设备上的其他动作发布器。先在终端 A 启动端侧，再在终端 B 运行云侧样例。两个终端都从仓库根目录启动，使用各自有权访问该实例的接入 ZIP。

```sh
# 终端 A · 本体空运行
export GENISOM_L1_HOST="<ROBOT_HOST>"
genisom-l1-vln safety --bundle /path/to/device.zip \
  --manifest /path/to/signed-actions.json --rounds 1 --duration 120
```

```sh
# 终端 B · 发布已签清单里的动作
python packages/cloudrobo-r2c/examples/genisom/l1/genisom_l1_cloud_adapter.py \
  --mode dry-run --exclusive-session --bundle /path/to/test-side-bundle.zip --prompt-password \
  --project-id "<PROJECT_ID>" --device-id "<DEVICE_ID>" \
  --manifest /path/to/signed-actions.json --rounds 1 --duration 90
```

按观测 ID 将发布端的动作与端侧 `actions.jsonl` 对照，核对清单摘要、动作编号和 `hardware_dispatch=skipped_dry_run`，现场确认本体静止。

#### 执行签认动作并核对回读

在完成签认空运行后，验证真机能执行同一清单中的动作，并按预期回报姿态。

使用端侧 `--execute` 和云侧 `--mode approved`，两边沿用同一清单和轮数。端侧需由现场人员在前台设置 `GENISOM_L1_ENABLE_MOTION=1` 后启动，并把端侧回读超时与云侧时长设到足够覆盖清单的停留时间。

#### 没有平台连接时，在本机验证同一签认清单

通过本机 Zenoh 验证已签动作的双向收发和端侧映射，适合在联云前检查同一份清单。

沿用[本地双向通信验证](#本地双向通信验证)的 Zenoh 地址和启动顺序。两端使用签认清单上的项目 ID、设备 ID 和同一份 JSON。终端 A 用测试标记回发命令，加上 `--manifest /path/to/signed-actions.json` 并将示例 ID 换成清单里的 ID。终端 B 先在私有临时目录生成带记录器的空运行配置，然后启动端侧。

```sh
# 终端 B · 填写机器人地址和清单上的值
export GENISOM_L1_HOST="<ROBOT_HOST>"
export REVIEW_JSON=/path/to/signed-actions.json
export REVIEW_PROJECT="<PROJECT_ID>" REVIEW_DEVICE="<DEVICE_ID>"
export REVIEW_RUN="$(mktemp -d)"

python - <<'PY'
import os
from pathlib import Path
from types import SimpleNamespace

import yaml
from cloudrobo_r2c.robots.genisom.l1.safety_plan import load_signed_plan
from cloudrobo_r2c.robots.genisom.l1.vln import prepare_config

run = Path(os.environ["REVIEW_RUN"])
manifest = Path(os.environ["REVIEW_JSON"]).resolve(strict=True)
project, device = os.environ["REVIEW_PROJECT"], os.environ["REVIEW_DEVICE"]
plan = load_signed_plan(manifest, project, device)
args = SimpleNamespace(command="safety", config=None, manifest=None, execute=False)
config = prepare_config(args, run)
config["hardware"]["config"].update(
    safety_manifest=str(manifest), safety_project_id=project, safety_device_id=device,
    safety_timeout_s=max(step.min_hold_s for step in plan.steps) + 30,
)
(run / "edge.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
print(f"清单摘要 {plan.digest}，本机记录目录 {run}")
PY

cloudrobo r2c client --client-config '' \
  --project-id "$REVIEW_PROJECT" --device-id "$REVIEW_DEVICE" --client-id l1-edge \
  --mode peer --endpoint-role connect --endpoints tcp/127.0.0.1:17447 \
  --robot-config "$REVIEW_RUN/edge.yaml" --log-level DEBUG --duration 90
```

本机验收同样对照动作编号、观测 ID 和 `skipped_dry_run`，记录见 `$REVIEW_RUN/actions.jsonl`。

### CloudRobo 单次站立技能

先确认云端单次站立技能的回包能由端侧解析，再按需完成一次现场授权执行。

选择与 `genisom_stand_once_v1` 单步动作契约匹配的云端技能，用专用入口启动空运行。

```sh
export GENISOM_L1_HOST="<ROBOT_HOST>"
genisom-l1-vln stand --bundle /path/to/device.zip --duration 60
```

核对端侧按观测 ID 记录站立回包并跳过硬件执行。需要现场实测时，在前台设置 `GENISOM_L1_ENABLE_MOTION=1`，给同一命令加 `--execute`，按终端提示输入 `STAND` 授权一次，然后在控制台触发对应技能。以现场姿态和端侧固件反馈确认结果。

## 本地验证

在接真机前，验证 L1 适配逻辑和云侧样例的消息编码。两项检查都从仓库根目录启动。

### 运行 L1 回归测试

运行该型号的定向测试，覆盖观测、动作映射和相关联调行为。

```sh
python -m pytest packages/cloudrobo-r2c/tests/genisom/l1 -q
```

### 离线预览云侧测试标记

用两轮编码结果核对测试标记的内容和顺序。

```sh
python packages/cloudrobo-r2c/examples/genisom/l1/genisom_l1_cloud_adapter.py --rounds 2
```

看到 `preview_complete`、`count=6` 和 `hardware=false` 表示离线预览完成。

## 从厂商独立包迁移

将厂商独立包中的操作步骤迁移到本仓库，保留相同的运行目的，使用当前安装包提供的入口。按下表换成对应命令和前文列出的 YAML。

| 原独立包用法 | 本仓库入口 |
| --- | --- |
| `bash install.sh` | 本页「安装」中的仓库依赖安装步骤 |
| `genisom-l1 --summary status --samples 4` | 同名状态命令 |
| `python tests/loopback_r2c.py` | `python -m cloudrobo_r2c.robots.genisom.l1.loopback_r2c`。保留所需的 `--native-telemetry`、`--sim-cloud-model` 或超时参数 |
| `python tests/keyboard_r2c.py --native` | `genisom-l1-keyboard --native`，按本页的键盘操控步骤执行 |
| `python -m r2c_sdk.cloudroboclient --bundle ...` | `cloudrobo r2c client --bundle ... --robot-config ...` |
| `genisom-vln inspect/cloud/safety/stand/reset-model/review` | `genisom-l1-vln` 下的同名子命令 |
