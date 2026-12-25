# cloudrobo-train 使用示例

## CLI 示例

### 创建训练任务

```bash
cloudrobo train create-task --config-file train-config.json
```

其中 `train-config.json` 示例：

```json
{
  "name": "my-finetune",
  "train_mode": "MODEL_TUNING",
  "train_method": "LORA",
  "algorithm": {
    "algorithm_asset_id": "c1d2e3f4-a5b6-7890-cdef-901234567890",
    "algorithm_version_id": "v0.0.1"
  },
  "input_models": [
    {
      "model_asset_id": "a9b0c1d2-e3f4-5678-abcd-789012345678",
      "model_name": "my-base-model",
      "version_id": "b1c2d3e4-f5a6-7890-bcde-012345678901",
      "version_name": "v0.0.1"
    }
  ],
  "datasets": [{"dataset_asset_id": "b0c1d2e3-f4a5-6789-bcde-890123456789"}],
  "inputs": [
    {
      "source_type": "SFS_TURBO",
      "cache_id": "cache-123",
      "name": "turbo-mount",
      "local_dir": "/mnt/turbo",
      "access_method": "RW"
    }
  ],
  "output_models": [
    {
      "save_mode": "NEW_MODEL",
      "model_name": "my-finetune-output",
      "version_name": "v0.0.1"
    }
  ],
  "checkpoint_max_keep": 10,
  "output_retention_days": 14,
  "spec": "Ascend: 1 * SNT9B2 | 24 vCPUs | 192 GiB"
}
```

> `source_type=SFS_TURBO` 时 `cache_id` 与 `sfs_relative_path` 二选一；`inputs` 的其余字段（如 `asset_id`、`url_path`、`local_dir`、`access_method`）会整体透传给服务端。`checkpoint_max_keep` 取值 1-50，`output_retention_days` 取值 1-9999。

### 创建仿真强化学习任务

```bash
cloudrobo train create-task --sim-rl --config-file sim-rl-config.json
```

### 查看训练中的任务

```bash
cloudrobo train list-tasks --status RUNNING
```

### 查看仿真强化学习任务

```bash
cloudrobo train list-tasks --sim-rl --status RUNNING
```

### 查看任务详情

```bash
cloudrobo train show-task --task-id b8c9d0e1-f2a3-4567-bcde-678901234567
cloudrobo train show-task --sim-rl --task-id b8c9d0e1-f2a3-4567-bcde-678901234567
```

### 统计各状态任务数量

```bash
cloudrobo train stats --workspace-id <workspace-id>
cloudrobo train stats --sim-rl --workspace-id <workspace-id>
```

### 停止任务

```bash
cloudrobo train stop-task --task-id b8c9d0e1-f2a3-4567-bcde-678901234567
cloudrobo train stop-task --sim-rl --task-id b8c9d0e1-f2a3-4567-bcde-678901234567
```

### 重启/续训任务

```bash
# 仅 DRAFT 草稿可提交（语义=编辑草稿并提交）；非 DRAFT 会报错
cloudrobo train restart-task --task-id b8c9d0e1-f2a3-4567-bcde-678901234567

# 修改配置后提交草稿（草稿状态不能修改 name）
cloudrobo train restart-task --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --config '{"description":"updated","spec":"Ascend: 2 * SNT9B2 | 48 vCPUs | 384 GiB"}'

# 使用配置文件修改后提交草稿
cloudrobo train restart-task --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --config-file restart-config.json

# 续训（算法支持续训时；空 body 兼容旧行为）
cloudrobo train resume-task --task-id b8c9d0e1-f2a3-4567-bcde-678901234567

# 指定 checkpoint 目录与输出发布方式
cloudrobo train resume-task --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --resume-ckpt-dir checkpoint_1000 \
  --output-model '{"save_mode":"NEW_MODEL","model_name":"out1","version_name":"v0.0.2"}'
```

`restart-config.json` 示例：

```json
{
  "description": "updated description",
  "input_models": [{"model_asset_id": "new-model-id"}],
  "datasets": [{"dataset_asset_id": "new-dataset-id"}],
  "spec": "Ascend: 2 * SNT9B2 | 48 vCPUs | 384 GiB",
  "parameters": "[{\"key\":\"batch_size\",\"value\":\"64\"}]"
}
```

### 克隆仿真强化学习任务

```bash
cloudrobo train clone-task --task-id b8c9d0e1-f2a3-4567-bcde-678901234567
```

### 删除任务

```bash
cloudrobo train delete-tasks --task-id b8c9d0e1-f2a3-4567-bcde-678901234567
cloudrobo train delete-tasks --sim-rl --task-id b8c9d0e1-f2a3-4567-bcde-678901234567
```

### 保存草稿

```bash
cloudrobo train save-draft --config '{"name":"my-draft","train_mode":"MODEL_TUNING","algorithm":{"algorithm_asset_id":"<algorithm-asset-id>"},"spec":"Ascend: 1 * SNT9B2"}'
cloudrobo train save-draft --sim-rl --config '{"name":"sim-draft"}'
```

### 查看 checkpoint / 注册 checkpoint

```bash
# 仅普通训练任务；status 仅 UNREGISTERED/PROCESSING/SUCCESS/FAILED
cloudrobo train list-checkpoints --task-id <task-id> --order DESC --status SUCCESS

# 注册 checkpoint（save_mode 缺省 NEW_VERSION；可选 NEW_MODEL/NEW_VERSION）
cloudrobo train register-checkpoint --task-id <task-id> --checkpoint-name checkpoint_1000 \
  --save-mode NEW_VERSION --version-name 0.0.2
```

### 查看训练阶段

```bash
cloudrobo train get-stages --task-id b8c9d0e1-f2a3-4567-bcde-678901234567
```

### 查看资源使用

```bash
cloudrobo train get-resource-usage --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --metric gpu_util --start 1716000000 --end 1716003600
```

### 获取训练日志

```bash
cloudrobo train get-logs --task-id b8c9d0e1-f2a3-4567-bcde-678901234567
cloudrobo train get-logs --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 --file-name worker0.log --catalog logs
```

### 获取日志签名URL

```bash
cloudrobo train get-signed-url --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --file-source TRAIN --file-name worker0.log
```

### 获取训练事件

```bash
cloudrobo train get-events --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --start-time 1716000000000 --end-time 1716003600000 --level Error
```

### 注册训练产物

训练完成后可将产物注册为模型资产版本（仅终态任务可用；异步执行，通过任务详情 `output_models[0].output_register_status` 轮询进度）：

```bash
# 为已有模型新增版本
cloudrobo train register-output --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --save-mode NEW_VERSION --model-asset-id ma-1234 --version-name 0.0.2

# 新建模型
cloudrobo train register-output --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --save-mode NEW_MODEL --model-name my-output --version-name 0.0.1

# 仿真强化学习任务产物注册
cloudrobo train register-output --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 --sim-rl
```

## SDK 示例

### 基本训练流程

```python
from cloudrobo_train.client import TrainClient
from cloudrobo_core.sdk import Config, HttpClient
import time

config = Config()
http = HttpClient(config)
client = TrainClient(http)

task = client.create_train_task(
    {
        "name": "my-finetune",
        "train_mode": "MODEL_TUNING",
        "algorithm": {"algorithm_asset_id": "c1d2e3f4-a5b6-7890-cdef-901234567890"},
        "input_models": [
            {
                "model_asset_id": "a9b0c1d2-e3f4-5678-abcd-789012345678",
                "model_name": "my-base-model",
                "version_id": "b1c2d3e4-f5a6-7890-bcde-012345678901",
                "version_name": "v0.0.1",
            }
        ],
        "datasets": [{"dataset_asset_id": "b0c1d2e3-f4a5-6789-bcde-890123456789"}],
        "output_models": [{"save_mode": "NEW_MODEL", "model_name": "my-finetune-output"}],
        "spec": "Ascend: 1 * SNT9B2 | 24 vCPUs | 192 GiB",
    }
)
print(f"Training started: {task['task_id']}")

# 终态包含 FINISHED/STOPPED/FAILED/RUN_FAILED/ABNORMAL/DELETED 等
TERMINAL_STATES = {"FINISHED", "STOPPED", "FAILED", "RUN_FAILED", "ABNORMAL", "DELETED"}
while True:
    detail = client.show_train_task(task["task_id"])
    state = detail.get("status")
    print(f"Status: {state}")
    if state in TERMINAL_STATES:
        break
    time.sleep(30)
```

### 任务管理

```python
tasks = client.list_train_tasks(status="RUNNING")

client.stop_train_task("b8c9d0e1-f2a3-4567-bcde-678901234567")

# 仅 DRAFT 草稿可提交
client.restart_train_task("b8c9d0e1-f2a3-4567-bcde-678901234567")

# 提交草稿并修改配置
client.restart_train_task(
    "b8c9d0e1-f2a3-4567-bcde-678901234567",
    req={"description": "updated", "spec": "Ascend: 2 * SNT9B2"},
)

client.batch_delete_train_tasks(["b8c9d0e1-f2a3-4567-bcde-678901234567", "d0e1f2a3-b4c5-6789-defa-890123456789"])

# 续训：空 body（旧行为）或提供 checkpoint / output_model
client.resume_train_task("b8c9d0e1-f2a3-4567-bcde-678901234567")
client.resume_train_task(
    "b8c9d0e1-f2a3-4567-bcde-678901234567",
    resume_ckpt_dir="checkpoint_1000",
    output_model={"save_mode": "NEW_MODEL", "model_name": "out1"},
)

client.count_train_tasks_by_status("<workspace-id>")
```

### 草稿和监控

```python
draft = client.save_draft(
    {
        "name": "my-draft",
        "train_mode": "MODEL_TUNING",
        "algorithm": {"algorithm_asset_id": "<algorithm-asset-id>"},
        "spec": "Ascend: 1 * SNT9B2",
    }
)

stages = client.list_train_stages("b8c9d0e1-f2a3-4567-bcde-678901234567")

usage = client.show_resource_usage(
    "b8c9d0e1-f2a3-4567-bcde-678901234567",
    metric="gpu_util",
    start=1716000000,
    end=1716003600,
)

logs = client.get_log_content("b8c9d0e1-f2a3-4567-bcde-678901234567", file_name="worker0.log")

events = client.list_events(
    "b8c9d0e1-f2a3-4567-bcde-678901234567",
    start_time=1716000000000,
    end_time=1716003600000,
)

signed = client.get_log_signed_url(
    "b8c9d0e1-f2a3-4567-bcde-678901234567",
    file_source="TRAIN",
    file_name="worker0.log",
)
```

### 更新任务

```python
client.update_train_task("b8c9d0e1-f2a3-4567-bcde-678901234567", {"description": "updated"})
```

### 查看/注册 checkpoint

```python
# 仅普通训练任务
checkpoints = client.list_train_checkpoints(
    "b8c9d0e1-f2a3-4567-bcde-678901234567",
    status="SUCCESS",
    order="DESC",
    limit=10,
)
client.register_train_checkpoint(
    "b8c9d0e1-f2a3-4567-bcde-678901234567",
    {
        "checkpoint_name": "checkpoint_1000",
        "save_mode": "NEW_VERSION",
        "model_asset_id": "<model-asset-id>",
        "model_type": "vla",
        "version_name": "0.0.2",
    },
)
```

### 注册训练产物

```python
# 普通训练任务产物注册（异步，轮询 output_models[0].output_register_status）
result = client.register_train_output(
    "b8c9d0e1-f2a3-4567-bcde-678901234567",
    {"save_mode": "NEW_VERSION", "model_asset_id": "ma-1234", "version_name": "0.0.2"},
)
print(result)  # {"asset_id": "...", "version_id": "...", "version_url": "obs://..."}

# 仿真强化学习任务产物注册
client.register_sim_rl_train_output(
    "b8c9d0e1-f2a3-4567-bcde-678901234567",
    {"save_mode": "NEW_MODEL", "model_name": "sim-out", "version_name": "0.0.1"},
)
```

### 仿真强化学习任务

```python
sim_task = client.create_sim_rl_task(
    {
        "name": "sim-job",
        "config_mode": "SIMPLE",
        "spec": "Ascend: 1 * SNT9B2",
        "input_models": [{"model_asset_id": "<model-asset-id>"}],
        "output_models": [{"save_mode": "NEW_MODEL", "model_name": "sim-output"}],
    }
)

# SimRL 查询：run_id 须为 1-21 位数字；execution_id 须为 UUID
client.list_sim_rl_tasks(status="RUNNING")
client.show_sim_rl_task(sim_task["task_id"])
client.stop_sim_rl_task(sim_task["task_id"])
client.copy_sim_rl_task(sim_task["task_id"])
client.delete_sim_rl_task(sim_task["task_id"])

client.count_sim_rl_tasks_by_status("<workspace-id>")
```
