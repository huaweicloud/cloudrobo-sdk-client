# 智身科技 钢镚L1 接入指南

L1 适配器运行在 Ubuntu 上位机上，通过 UDP 读取机器人关节状态。视觉导航配置会将前摄图像与里程计、惯性测量单元（IMU）数据配对，供 CloudRobo Track Flash 使用。以下步骤使用 Ubuntu 22.04（x86-64）和 Python 3.12。

## 机器人配置

型号配置位于 `packages/cloudrobo-r2c/src/cloudrobo_r2c/config/genisom/l1/`。选用对应的 YAML 文件，其中的 `hardware.type` 决定 R2C 加载哪个适配器。

| `hardware.type` | 配置文件 | 用途 |
| --- | --- | --- |
| `genisom_l1` | `genisom_l1.yaml` | 读取关节状态，支持本地控制 |
| `genisom_l1_vln` | `genisom_l1_vln.yaml` | 上报前摄、里程计和 IMU 数据，接入视觉导航 |
| `genisom_l1_safety` | `genisom_l1_safety.yaml` | 使用现场签认的动作清单进行联调 |
| `genisom_l1_stand` | `genisom_l1_stand.yaml` | 接入 CloudRobo 单次站立技能 |

四个实机配置均默认启用空运行（`runtime.dry_run: true`），并关闭硬件动作开关（`hardware.config.allow_motion: false`）。本地回归可以使用模拟配置 `genisom_l1_sim.yaml`。

## 安装并检查设备连接

在仓库根目录的 Python 3.12 环境中安装依赖和 R2C 运行组件。

```sh
python -m pip install -r requirements-dev-editable.txt
python -m pip install -e 'packages/cloudrobo-r2c[client,cloud-adapter]'
```

给机器人上电，让 Ubuntu 上位机连接机器人提供的无线热点。把 `<ROBOT_HOST>` 替换成机器人在该网络上的地址，然后检查路由、UDP 端口和状态回读。

```sh
export GENISOM_L1_HOST="<ROBOT_HOST>"
ip route get "$GENISOM_L1_HOST"
ss -H -lunp 'sport = :8080'
genisom-l1 --summary status --samples 4
```

路由应指向机器人所在的无线网络，启动客户端前端口检查应无输出。状态命令应显示 `connected=True` 和 `joints=12`。

## 本地键盘操控

确认活动区域清空，设备急停可用，然后在前台终端启动键盘客户端。

```sh
GENISOM_L1_ENABLE_MOTION=1 GENISOM_L1_ENABLE_FULL_INPUT=1 \
  GENISOM_L1_ENABLE_ESTOP=1 genisom-l1-keyboard --native
```

直接运行 `genisom-l1-keyboard` 会连接模拟器。

## CloudRobo 视觉导航

上位机连接机器人热点后，还需要保留可访问 CloudRobo 的网络。从 CloudRobo 下载目标机器人实例的接入 ZIP。端侧客户端用它连接和认证。将 `/path/to/device.zip` 替换成下载文件的路径，将 `<FRONT_CAMERA_RTSP_URL>` 替换成 L1 前摄的视频流地址。

先用 `inspect` 检查图像和位姿，再用 `cloud` 启动端侧空运行会话。

```sh
export GENISOM_L1_RTSP_URL="<FRONT_CAMERA_RTSP_URL>"
genisom-l1-vln inspect --duration 12
BUNDLE=/path/to/device.zip
genisom-l1-vln cloud --bundle "$BUNDLE" \
  --follow-xy --yaw-encoding half_angle --duration 0
```

确认终端显示 `Dry run: True`，且 CloudRobo 中设备已上线。在智能体调试页选择运行中的 Track Flash 服务和「泛化技能」。发送 `/reset <导航描述>`，等端侧收到复位回执后提交 `/infer`。空运行会发送观测并记录模型回包，跳过机器人动作执行。按 Ctrl+C 结束会话。

## 本地验证

在仓库根目录运行下面的命令。第一条执行 L1 回归测试，第二条离线预览云侧样例的两轮测试标记。

```sh
python -m pytest packages/cloudrobo-r2c/tests/genisom/l1 -q
python packages/cloudrobo-r2c/examples/genisom/l1/genisom_l1_cloud_adapter.py --rounds 2
```

如果使用安全动作配置，现场操作者可提供一份已签认的 JSON 清单，记录设备身份和获准验证的动作。云侧样例和机器人端的安全动作会话都通过 `--manifest` 读取该文件。
