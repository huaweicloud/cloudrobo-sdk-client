# 故障注入配置（手动验证错误提示用）

仅用于验证「模型返回 / 设备数据与配置不一致」时的错误提示，**不要用于正常联调**。
每份文件都是同目录上一级基线文件的完整副本，只有标注 `⚠ 故障注入` 的行不同；
基线本身未改动。

| 文件 | 侧 | 注入的错误 | 触发时机 | 预期日志（关键句） |
| --- | --- | --- | --- | --- |
| `fault_01_cloud_deserialize_mismatch.yaml` | 云端 cloud adapter | route 多配 `deserial_transform: ["json_unpack"]`；HTTP 客户端返回 dict | 每帧推理后 | `Failed to deserialize the model output (dict received): the JSON object must be str, bytes or bytearray, not dict. Please check the model response and the route's deserial_transform (msgpack_unpack for binary frames, json_unpack for JSON text).` |
| `fault_02_cloud_model_missing_key.yaml` | 云端 cloud adapter | `model_to_r2c` 第一条规则 `source_tensor` 写成 `"action"`（少 s） | 每帧推理后 | `KeyError: 'R2C action incomplete. Not ready: action (action). Please check the model response (it may not carry these fields) and the model_to_r2c rules. action for target 'joint_states.position': the model output keys are ['actions']'`（末尾为模型返回当前层级的 key） |
| `fault_03_cloud_model_rule_failure.yaml` | 云端 cloud adapter | `model_to_r2c` 末尾追加规则：取 `actions[0][0]` 标量后切片 | 每帧推理后 | `Convert Error: slice_start/slice_end can only be used with list/tuple values, the source value is <标量>, the convert rule is MapperRule(...). Please check the model response (it may not match the model_to_r2c rules).` |
| `fault_11_robot_r2c_to_device_missing_source.yaml` | 机器人 r2c client | `r2c_to_device` 追加规则，source 为不存在的 `joint_states.positions` | 收到 Actions（动作步）时 | `Failed to map the payload (r2c_to_device): "Missing required source field 'joint_states.positions' ...", the convert rule is MapperRule(...), source ... breaks at 'joint_states', whose keys are ['names', 'position', ...]; the model output keys are [...]`（只打印 key） |
| `fault_12_robot_device_to_r2c_transform.yaml` | 机器人 r2c client | `device_to_r2c` 的 `joint_states.position` 规则加 `transforms: jpeg_passthrough` | 每帧观测 | `Failed to fetch observation in control loop ... Failed to map the payload (device_to_r2c): jpeg_passthrough expects pre-encoded jpeg bytes input, got list ..., the source value is list[20] [前 8 个值]…, the convert rule is MapperRule(...)`（该项输出只给长度与前几个值） |
| `fault_13_robot_observation_build.yaml` | 机器人 r2c client | `device_to_r2c` 的 `joint_states.names` 改取 `joint_states.position`（数值当 names） | 每帧观测 | `Failed to fetch observation in control loop ... Failed to build the R2C observation from the mapped device data: Observations: Field 'joint_states.names[0]' must be str, got float` |

## 运行

云端三份基于 `r2c_config_wam_linglong_r06.yaml`（r06 HTTP 服务）：

```bash
python packages/cloudrobo-r2c/src/cloudrobo_r2c/inference/r2c_cloud_adapter.py \
  --bundle <cert.zip> --device-id <robot-device-id> \
  --cloud-config packages/cloudrobo-r2c/examples/linglong/config/fault_injection/fault_02_cloud_model_missing_key.yaml \
  --host-url http://<gpu-server>:8051
```

机器人三份基于 `robot_config.yaml`（`runtime.dry_run` 保持 `true`，错误发生在映射阶段，
与是否真机执行无关）：

```bash
cloudrobo r2c client --robot-config \
  packages/cloudrobo-r2c/examples/linglong/config/fault_injection/fault_12_robot_device_to_r2c_transform.yaml
```

`fault_11` 需要云端下发 Actions（或向 `inference/actions` 主题发布一段动作）才会走到
`r2c_to_device`；`fault_12` / `fault_13` 启动后每帧观测即触发。

## 可选：WebSocket 文本帧场景

若有 `ws://` 推理服务会返回 JSON 文本，把 `fault_01` 的 `protocol` 改成 `type: ws`、
`endpoint: ws://<host>:<port>/<path>`，并把 `deserial_transform` 改为 `["msgpack_unpack"]`，
即可复现「期望 msgpack、服务返回 JSON 文本」：

```
Failed to deserialize the model output (str received): unpack(b) received extra data..
Please check the model response and the route's deserial_transform (msgpack_unpack for binary
frames, json_unpack for JSON text).
```

## 验证情况

- 六份配置均已用替代数据离线触发（不依赖机器人与推理服务）：云端三份经
  `normalize_config` 加载后按 adapter 的调用路径触发；机器人三份经
  `ConfigurableDeviceTranslator` 加载后以替代观测 / 动作步触发。上表的关键句为实际输出。
- 同一批替代数据下两份基线配置工作正常（云端产出 `Actions`，机器人产出 `Observations`）。
- 尚未在真机 / 真实 r06 服务上跑过：机器人当前断联，待恢复后按上面的命令实测。

## 恢复

改回基线文件（`../r2c_config_wam_linglong_r06.yaml` / `../robot_config.yaml`），或删除、
还原标注 `⚠ 故障注入` 的行。
