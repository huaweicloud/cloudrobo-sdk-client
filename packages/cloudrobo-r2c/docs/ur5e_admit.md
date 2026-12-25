# UR5e 导纳控制与云端推理

在未安装旧版 `r2c_sdk` 的独立环境中，从仓库根目录安装本地 SDK。以下命令使用 Python 3.12。

```bash
python3.12 -m venv .venv-ur5e
source .venv-ur5e/bin/activate
python3 -m pip install -e packages/cloudrobo-core \
  -e packages/cloudrobo-workspace -e packages/cloudrobo-resource \
  -e 'packages/cloudrobo-r2c[client,ur5e]'
python3 -m r2c_sdk.cloudroboclient --help
```

启动前请核对 [机器人配置](../src/cloudrobo_r2c/config/robot_ur5e_config_admit.yaml) 中的机器人 IP、相机序列号、夹爪和力传感器串口、原点及力限值。默认配置沿用源项目的设备参数，启动时会闭合夹爪并向设定原点运动。

在仓库外的运行目录中执行原命令。将平台签发的 ZIP 放在该目录的 `config/` 下，也可通过 `--bundle` 指定绝对路径。请勿将证书放在源码包目录内，项目构建时会复制其中的 ZIP。

```bash
python3 -m r2c_sdk.cloudroboclient \
  --robot-config config/robot_ur5e_config_admit.yaml \
  --bundle config/cert_config_Robot-a1z_20260909092429.zip
```

程序优先读取运行目录的 YAML，找不到时使用包内同名配置。需要调整设备参数时，可复制一份 YAML 到运行目录的 `config/` 下。保留 `hardware.type: ur5e_rtde_admit` 和 `runtime.minimal_infer: true`。

如果环境里也安装了旧版 `r2c_sdk`，Python 可能优先加载旧包。此时请将上面的入口替换为 `python3 -m cloudrobo_r2c.cloudroboclient_admit`，其余参数不变。两个入口共用同一实现，仅在创建本次客户端时加载导纳适配器，保留原有 CLI 和普通 UR5e 注册。
