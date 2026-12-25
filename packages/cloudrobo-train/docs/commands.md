# cloudrobo-train CLI 命令

## 命令概览

所有 `cloudrobo train` 子命令用于管理训练任务。普通训练任务与仿真强化学习任务共用同一组扁平命令，通过 `--sim-rl` 开关切换 API 面：未指定时操作 `/v1/training/train-tasks`，指定时操作 `/v1/training/rl-tasks/simulation`。

```bash
cloudrobo train [OPTIONS] COMMAND [ARGS]...
```

## 通用开关

以下命令支持 `--sim-rl` 开关，在普通训练任务与仿真强化学习任务之间切换：

`list-tasks`、`show-task`、`update-task`、`delete-tasks`、`stop-task`、`restart-task`、`save-draft`、`create-task`、`get-stages`、`get-resource-usage`、`get-logs`、`get-signed-url`、`get-events`、`stats`、`register-output`。

> 注：`resume-task`、`list-checkpoints`、`register-checkpoint` 仅适用于普通训练任务（仿真强化学习无对应端点）。`clone-task` 仅适用于仿真强化学习任务，普通训练任务不支持克隆。

### 任务状态枚举

| 状态 | 说明 | 终态 | 可注册产物 |
|------|------|------|------------|
| `DRAFT` | 草稿 | 否 | 否 |
| `CREATING` | 创建中 | 否 | 否 |
| `CREATE_FAILED` | 创建失败 | 是 | 否 |
| `WAITING` | 等待中 | 否 | 否 |
| `RUNNING` | 运行中 | 否 | 否 |
| `STOPPING` | 停止中 | 否 | 否 |
| `STOPPED` | 已停止 | 是 | 是 |
| `FINISHED` | 已完成 | 是 | 是 |
| `FAILED` | 失败 | 是 | 是 |
| `STOP_FAILED` | 停止失败 | 是 | 否 |
| `RUN_FAILED` | 运行失败 | 是 | 是 |
| `ABNORMAL` | 异常 | 是 | 是 |
| `SUBMIT_FAILED` | 提交失败 | 是 | 否 |
| `DELETING` | 删除中 | 否 | 否 |
| `DELETE_FAILED` | 删除失败 | 是 | 否 |
| `DELETED` | 已删除 | 是 | 否 |
| `NOT_EXIST` / `UNKNOWN` | 不存在 / 未知 | - | 否 |

> 产物注册（`register-output` / SDK `register_train_output`）仅支持可发布终态：`FINISHED`、`STOPPED`、`FAILED`、`RUN_FAILED`、`ABNORMAL`；`DELETED` 属于终态但不可注册。

### 本地校验与服务端错误码

- 取值范围：`checkpoint_max_keep` 1-50（缺省 10）；`output_retention_days` 1-9999（缺省 14）。
- SimRL 查询：`run_id` 为 1-21 位数字；`execution_id` 为合法 UUID。
- `inputs` 整体透传（不做子字段过滤）。当 `source_type=SFS_TURBO` 时，`cache_id` 与 `sfs_relative_path` 必须二选一。常用字段：`asset_id`、`asset_name`、`version_id`、`version_name`、`url_path`、`cache_id`、`sfs_relative_path`、`source_type`、`name`、`local_dir`、`access_method`（`local_dir`/`access_method` 仅对新增挂载项生效）。
- `algorithm` 为 `AlgorithmRef`：`algorithm_asset_id`（必填）、`algorithm_version_id`（可选，缺省取最新）、`local_code_dir`（兜底）。
- `output_models` 提交字段：`model_asset_id`、`model_name`、`version_id`、`version_name`、`save_mode`；`model_type` / `skills` / `strict` / `output_local_dir` 位于任务顶级。其中 `save_mode` 取值 `NEW_MODEL` / `NEW_VERSION` / `NOT_SAVE`；`CUSTOM_TRAINING` 仅支持 `NEW_MODEL` / `NOT_SAVE`（`NEW_VERSION` 报 400，错误码 `02400223`）。客户端不会改写用户传入的 `save_mode` / `version_id` / `version_name`，`version_name` 缺省由服务端自动分配。
- 服务端新增错误码范围 `02400185`-`02400227`；下游 4xx 不再被包装为 5xx。CLI 错误详情会携带 `[error_code]` 前缀，便于定位问题。

---

## create-task

创建训练任务（通用，提交完整配置 JSON）。支持 `--sim-rl` 切换到仿真强化学习任务创建。

```bash
cloudrobo train create-task [--config <json> | --config-file <path>] [--sim-rl] [--workspace-id <id>] [--verbose]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--config` | 否 | 任务配置(JSON字符串)，与 `--config-file` 二选一 |
| `--config-file` | 否 | 任务配置文件路径（PowerShell 推荐），与 `--config` 二选一 |
| `--sim-rl` | 否 | 创建仿真强化学习任务 |
| `--workspace-id` | 否 | 工作空间ID，覆盖配置中的 `workspace_id` |
| `--verbose`, `-v` | 否 | 展示待提交内容详情 |

> 普通训练任务创建时会补齐 `checkpoint_max_keep=10`、`output_retention_days=14` 并校验取值范围；`inputs` 中 `source_type=SFS_TURBO` 会校验 `cache_id`/`sfs_relative_path` 二选一。`output_models.save_mode` 允许 `NEW_MODEL` / `NEW_VERSION` / `NOT_SAVE`（`CUSTOM_TRAINING` 仅允许 `NEW_MODEL` / `NOT_SAVE`）。

---

## list-tasks

列出训练任务，默认以表格形式展示。支持 `--json` 切换为原始 JSON 输出。支持 `--sim-rl` 列出仿真强化学习任务。

**表格列说明**：
- 普通训练任务（7列）：作业名称/ID、状态、训练方式、实例规格、运行记录、创建者、创建时间
- 仿真强化学习任务（6列）：作业名称/ID、状态、来源模型、实例规格、创建者、创建时间

```bash
cloudrobo train list-tasks [options] [--sim-rl] [--json]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--name` | 否 | 按任务名称模糊查询 |
| `--status` | 否 | 按状态过滤（可多次指定） |
| `--train-mode` | 否 | 按训练模式过滤（可多次指定，仅普通训练）：`MODEL_TUNING`/`CUSTOM_TRAINING`（`TRAIN_FROM_SCRATCH` 为历史值，仅用于查询历史任务） |
| `--offset` | 否 | 偏移量 |
| `--limit` | 否 | 每页数目 |
| `--order` | 否 | 排序方式（DESC/ASC） |
| `--user-name` | 否 | 按创建者名称过滤 |
| `--group-id` | 否 | 按执行组 ID 过滤 |
| `--run-id` | 否 | 按运行 ID 过滤 |
| `--execution-id` | 否 | 按执行 ID 过滤 |
| `--include-archived` | 否 | 包含已归档任务 |
| `--include-history` | 否 | 包含历史记录 |
| `--only-total` | 否 | 仅返回总数 |
| `--exact-name` | 否 | 精确匹配名称 |
| `--order-time` | 否 | 排序时间字段（仅普通训练） |
| `--order-by` | 否 | 排序字段（仅 SimRL） |
| `--display-type` | 否 | 显示类型 |
| `--type` | 否 | 任务类型（仅普通训练） |
| `--sim-rl` | 否 | 列出仿真强化学习任务 |
| `--json` | 否 | 输出原始 JSON 而非表格 |

**示例**:
```bash
cloudrobo train list-tasks --status RUNNING
cloudrobo train list-tasks --sim-rl --status RUNNING
cloudrobo train list-tasks --json
cloudrobo train list-tasks --name my-task --limit 5
```

---

## show-task

查看训练任务详情。支持 `--sim-rl`。

```bash
cloudrobo train show-task --task-id <id> [--sim-rl]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--task-id` | 是 | 任务 ID |
| `--sim-rl` | 否 | 查看仿真强化学习任务 |

---

## update-task

更新训练任务名称和描述。支持 `--sim-rl`。

```bash
cloudrobo train update-task --task-id <id> [--config <json> | --config-file <path>] [--sim-rl]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--task-id` | 是 | 任务 ID |
| `--config` | 否 | 更新配置(JSON)，与 `--config-file` 二选一 |
| `--config-file` | 否 | 更新配置文件路径，与 `--config` 二选一 |
| `--sim-rl` | 否 | 更新仿真强化学习任务 |

---

## delete-tasks

删除训练任务。普通任务走批量删除；仿真强化学习任务逐个删除。支持 `--sim-rl`。

```bash
cloudrobo train delete-tasks --task-id <id> [--task-id <id> ...] [--sim-rl]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--task-id` | 是 | 任务ID（可重复多次） |
| `--sim-rl` | 否 | 删除仿真强化学习任务 |

**示例**:
```bash
cloudrobo train delete-tasks --task-id b8c9d0e1-f2a3-4567-bcde-678901234567
cloudrobo train delete-tasks --sim-rl --task-id b8c9d0e1-f2a3-4567-bcde-678901234567
```

---

## stop-task

停止训练任务。支持 `--sim-rl`。

```bash
cloudrobo train stop-task --task-id <id> [--sim-rl]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--task-id` | 是 | 任务 ID |
| `--sim-rl` | 否 | 停止仿真强化学习任务 |

---

## restart-task

提交草稿（语义=编辑草稿并提交），支持修改配置。支持 `--sim-rl`。

**状态约束**：
- 普通训练任务与仿真强化学习任务均**仅允许 `DRAFT` 状态**重启。
- 非 `DRAFT` 状态调用会返回清晰错误（服务端消息为 `Retrain is deprecated.`，HTTP 400）；CLI 提示算法支持续训时使用 `resume-task`，否则新建任务（仿真强化学习也可使用 `clone-task` 复制配置）。
- `DRAFT` 状态重启时不能修改作业 `name`；其余字段可修改。
- 由于非草稿重启已不可达，不再存在“非草稿不可修改 `name`/`train_mode`/`train_method`”的分支。

**output_models 处理**：
- 客户端不再自动改写 `save_mode`，也不会递增 `version_name`；用户传入的 `save_mode` / `version_id` / `version_name` 原样透传。
- `output_models` 元素仅保留提交字段 `model_asset_id` / `model_name` / `version_id` / `version_name` / `save_mode`；`model_type` / `skills` / `strict` / `output_local_dir` 位于任务顶级并随请求顶级字段携带。
- 未提供 `version_name` 时由服务端自动分配；`CUSTOM_TRAINING` 输出仅允许 `NEW_MODEL` / `NOT_SAVE`，`NEW_VERSION` 报 400（`02400223`）；续训派生任务使用 `NEW_VERSION` 时目标必须是原任务的模型（`02400225`）。

```bash
cloudrobo train restart-task --task-id <id> [--config <json>] [--config-file <path>] [--sim-rl] [--workspace-id <id>] [--verbose]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--task-id` | 是 | 任务 ID |
| `--config` | 否 | 修改配置(JSON字符串) |
| `--config-file` | 否 | 修改配置文件路径 |
| `--sim-rl` | 否 | 重启仿真强化学习任务（仅 DRAFT） |
| `--workspace-id` | 否 | 工作空间ID |
| `--verbose`, `-v` | 否 | 展示提交内容详情 |

**示例**：
```bash
# 使用原配置提交草稿
cloudrobo train restart-task --task-id b8c9d0e1-f2a3-4567-bcde-678901234567

# 修改描述和规格后提交草稿
cloudrobo train restart-task --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --config '{"description":"updated","spec":"Ascend: 2 * SNT9B2 | 48 vCPUs | 384 GiB"}'

# 使用配置文件修改后提交草稿
cloudrobo train restart-task --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --config-file restart-config.json
```

---

## resume-task

续训训练任务（仅普通训练任务，仿真强化学习无此端点）。算法支持续训时使用本命令；不支持时请新建任务。

```bash
cloudrobo train resume-task --task-id <id> [--resume-ckpt-dir <dir>] [--output-model <json>]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--task-id` | 是 | 任务 ID |
| `--resume-ckpt-dir` | 否 | 续训使用的 checkpoint 目录，如 `checkpoint_1000` |
| `--output-model` | 否 | 原任务已发布过最终产物时的发布方式选择（JSON 对象），如 `'{"save_mode":"NEW_MODEL","model_name":"out1","version_name":"v1"}'` |

**请求体说明**：两个可选参数均不提供时发送空 body（兼容旧行为）；提供时组装为
`{"resume_ckpt_dir": "checkpoint_<step>", "output_model": {"save_mode": "...", "model_name": "...", "model_asset_id": "...", "version_name": "..."}}`，其中 `output_model` 仅包含提供的字段（`save_mode` 必填于对象语义，其余可选）。

**示例**：
```bash
# 旧行为（空 body）
cloudrobo train resume-task --task-id b8c9d0e1-f2a3-4567-bcde-678901234567

# 指定 checkpoint 目录与产物发布方式
cloudrobo train resume-task --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --resume-ckpt-dir checkpoint_1000 \
  --output-model '{"save_mode":"NEW_MODEL","model_name":"out1"}'
```

---

## clone-task

克隆仿真强化学习任务（仅支持 SimRL，普通训练任务不支持克隆；训练任务 `copy` 端点不通过 CLI 暴露，`clone-task` 保持 SimRL-only）。

```bash
cloudrobo train clone-task --task-id <id> [--config <json>] [--config-file <path>] [--workspace-id <id>] [--verbose]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--task-id` | 是 | 仿真强化学习任务 ID |
| `--config` | 否 | 克隆时覆盖配置(JSON) |
| `--config-file` | 否 | 克隆时覆盖配置的文件路径 |
| `--workspace-id` | 否 | 目标工作空间ID |
| `--verbose`, `-v` | 否 | 展示提交内容详情 |

---

## save-draft

保存训练配置草稿。支持 `--sim-rl`。

```bash
cloudrobo train save-draft [--config <json> | --config-file <path>] [--sim-rl] [--workspace-id <id>] [--verbose]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--config` | 否 | 任务配置(JSON)，与 `--config-file` 二选一 |
| `--config-file` | 否 | 任务配置文件路径，与 `--config` 二选一 |
| `--sim-rl` | 否 | 保存仿真强化学习任务草稿 |
| `--workspace-id` | 否 | 工作空间ID |
| `--verbose`, `-v` | 否 | 展示待提交内容详情 |

---

## stats

统计各状态训练任务数量。支持 `--sim-rl`。

```bash
cloudrobo train stats --workspace-id <id> [--user-id <id>] [--sim-rl]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--workspace-id` | 否 | 工作空间ID（不提供时使用默认工作空间） |
| `--user-id` | 否 | 用户ID |
| `--sim-rl` | 否 | 统计仿真强化学习任务 |

---

## get-stages

获取训练阶段信息。支持 `--sim-rl`。

```bash
cloudrobo train get-stages --task-id <id> [--sim-rl]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--task-id` | 是 | 任务 ID |
| `--sim-rl` | 否 | 获取仿真强化学习任务阶段 |

---

## get-resource-usage

查看资源使用情况。支持 `--sim-rl`。

```bash
cloudrobo train get-resource-usage --task-id <id> --metric <m> --start <ts> --end <ts> [--worker-index <n>] [--step <n>] [--sim-rl]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--task-id` | 是 | 任务 ID |
| `--metric` | 是 | 指标类型：cpu_util/cpu_used_core/mem_util/mem_used_mb/npu_util/npu_mem_util/npu_mem_used_mb/gpu_util/gpu_mem_util/gpu_mem_used_mb/network_tx_rate/network_rx_rate/disk_read_kb/disk_write_kb |
| `--start` | 是 | 起始时间戳（秒） |
| `--end` | 是 | 结束时间戳（秒） |
| `--worker-index` | 否 | Worker序号，省略表示作业平均值 |
| `--step` | 否 | 采样间隔（秒），默认60 |
| `--sim-rl` | 否 | 查看仿真强化学习任务资源使用 |

**示例**:
```bash
cloudrobo train get-resource-usage --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 --metric gpu_util --start 1716000000 --end 1716003600
```

---

## get-logs

获取训练日志内容。支持 `--sim-rl`。

```bash
cloudrobo train get-logs --task-id <id> [--file-name <name>] [--log-name-pre <pre>] [--work-num <n>] [--catalog <c>] [--start-byte <n>] [--end-byte <n>] [--offset <n>] [--limit <n>] [--sim-rl]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--task-id` | 是 | 任务 ID |
| `--file-name` | 否 | 日志文件名称 |
| `--log-name-pre` | 否 | 日志文件名前缀（file_name 优先） |
| `--work-num` | 否 | 多机训练节点序号 |
| `--catalog` | 否 | 文件目录类型：logs/metrics |
| `--start-byte` | 否 | 起始字节 |
| `--end-byte` | 否 | 结束字节 |
| `--offset` | 否 | 起始页 |
| `--limit` | 否 | 每页条数 |
| `--sim-rl` | 否 | 获取仿真强化学习任务日志 |

**示例**:
```bash
cloudrobo train get-logs --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 --file-name worker0.log --catalog logs
```

---

## get-signed-url

获取日志文件下载签名URL。支持 `--sim-rl`。

```bash
cloudrobo train get-signed-url --task-id <id> --file-source <src> --file-name <name> [--catalog <c>] [--sim-rl]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--task-id` | 是 | 任务 ID |
| `--file-source` | 是 | 日志类型：EVALUATE/TRAIN/TRAINING_METRICS/EVALUATE_REPORT/COMPILE/COMPARISON_LOG/COMPARISON_REPORT/BADCASE |
| `--file-name` | 是 | 日志文件名称 |
| `--catalog` | 否 | 文件目录类型：logs/metrics |
| `--sim-rl` | 否 | 获取仿真强化学习任务签名URL |

---

## get-events

获取训练事件。支持 `--sim-rl`。

```bash
cloudrobo train get-events --task-id <id> --start-time <ts> --end-time <ts> [--level <l>] [--source <s>] [--pattern <p>] [--offset <n>] [--limit <n>] [--order <o>] [--sim-rl]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--task-id` | 是 | 任务 ID |
| `--start-time` | 是 | 开始时间戳（毫秒） |
| `--end-time` | 是 | 结束时间戳（毫秒） |
| `--level` | 否 | 事件级别：Info/Warning/Error |
| `--source` | 否 | 事件来源：K8S/Job/Task |
| `--pattern` | 否 | 事件内容匹配模式 |
| `--offset` | 否 | 起始页 |
| `--limit` | 否 | 每页数目 |
| `--order` | 否 | 排序方式：DESC/ASC |
| `--sim-rl` | 否 | 获取仿真强化学习任务事件 |

**示例**:
```bash
cloudrobo train get-events --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 --start-time 1716000000000 --end-time 1716003600000 --level Error
```

---

## list-checkpoints

获取训练任务 checkpoint 列表（仅普通训练任务，仿真强化学习无此端点）。

```bash
cloudrobo train list-checkpoints --task-id <id> [--offset <n>] [--limit <n>] [--order <o>] [--status <s>] [--name <name>]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--task-id` | 是 | 任务 ID |
| `--offset` | 否 | 起始页 |
| `--limit` | 否 | 每页条数（1-50，默认 10） |
| `--order` | 否 | 排序方向：`ASC` / `DESC` |
| `--status` | 否 | 注册状态：`UNREGISTERED` / `PROCESSING` / `SUCCESS` / `FAILED` |
| `--name` | 否 | checkpoint 名称模糊搜索 |

**响应说明**：响应新增 `obs_path`（管控资产位于 OP 桶时不返回）。状态枚举仅上述 4 个值（无 `PENDING`/`EXPIRED`）。

**示例**:
```bash
cloudrobo train list-checkpoints --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --status SUCCESS --order DESC --limit 20
```

---

## register-checkpoint

注册 checkpoint 为模型资产版本（仅普通训练任务，仿真强化学习无此端点）。

```bash
cloudrobo train register-checkpoint --task-id <id> --checkpoint-name <name> \
  [--save-mode NEW_VERSION|NEW_MODEL] [--version-name <ver>] [--model-name <name>] \
  [--model-asset-id <id>] [--model-type <type>] [--verbose]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--task-id` | 是 | 任务 ID |
| `--checkpoint-name` | 是 | checkpoint 名称 |
| `--save-mode` | 否 | 保存方式：`NEW_VERSION` / `NEW_MODEL`；缺省 `NEW_VERSION` |
| `--version-name` | 否 | 版本标签（可选，缺省由服务端自动分配） |
| `--model-name` | 否 | 模型名称（`NEW_MODEL` 模式必填；留空回退任务创建时的输出配置） |
| `--model-asset-id` | 否 | 模型资产ID（留空回退任务创建时的输出配置） |
| `--model-type` | 否 | 模型类型 |
| `--verbose`, `-v` | 否 | 展示提交内容详情 |

**请求与响应说明**：
- 请求体字段：`checkpoint_name`（必填）、`save_mode`、`version_name`、`model_name`、`model_asset_id`、`model_type`。
- `save_mode` 缺省为 `NEW_VERSION`；`model_name`/`model_asset_id` 留空时回退任务创建时的输出配置。
- 任务未配置输出信息时：`NEW_VERSION` 必须请求携带 `model_asset_id`（错误码 `02400206`），`NEW_MODEL` 必须携带 `model_name`，`NOT_SAVE` 拒绝（`02400205`）。
- `model_type` 按任务级 → `output_models[0]` → `input_models[0]` → 请求顺序回退，全空报 `02400195`。
- 已 `SUCCESS` 的记录重新保存时请求参数不生效（复用 DB 值）。
- 响应 `status=PROCESSING`，状态枚举仅 `UNREGISTERED` / `PROCESSING` / `SUCCESS` / `FAILED`（无 `PENDING`/`EXPIRED`）；响应可能包含 `obs_path`（管控资产位于 OP 桶时不返回）。

**示例**:
```bash
cloudrobo train register-checkpoint --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --checkpoint-name checkpoint_1000 --save-mode NEW_VERSION --version-name 0.0.2

# 省略 save_mode 时默认 NEW_VERSION；省略 model_name/model_asset_id 时回退任务输出配置
cloudrobo train register-checkpoint --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --checkpoint-name checkpoint_1000
```

---

## register-output

将训练任务最终产物注册为模型资产版本（普通训练与仿真强化学习均支持，通过 `--sim-rl` 切换）。支持自动注册失败后重试、创建时未填输出资产信息后手动注册、任务未成功完成但想保存已产出产物三种场景。

**状态约束**：仅终态任务可调用：`FINISHED` / `STOPPED` / `FAILED` / `RUN_FAILED` / `ABNORMAL`（`DELETED` 虽为终态但不可注册）。

**异步语义**：创建任务时不预创建版本；注册成功后同步返回 `asset_id` / `version_id` / `version_url`，`version_id` 回填到任务详情；产物拷贝与版本信息在后台异步执行（分钟级）。通过 `show-task` 查看 `output_models[i]` 的 `output_register_status`（`UNREGISTERED` / `PROCESSING` / `SUCCESS` / `FAILED`）、`output_register_error`（含 `_en`）和 `file_size` 轮询进度；`FAILED` 时可修改信息重试。已成功注册的任务拒绝重复注册。

```bash
cloudrobo train register-output --task-id <id> [--save-mode NEW_VERSION|NEW_MODEL] \
  [--model-asset-id <id>] [--model-name <name>] [--version-name <ver>] [--sim-rl] [--verbose]
```

| 选项 | 必填 | 说明 |
|------|------|------|
| `--task-id` | 是 | 任务 ID |
| `--save-mode` | 否 | 保存方式：`NEW_VERSION`（默认）/`NEW_MODEL` |
| `--model-asset-id` | 否 | 模型资产 ID |
| `--model-name` | 否 | 模型名称（`NEW_MODEL` 模式必填） |
| `--version-name` | 否 | 版本标签（不传由服务端自动分配） |
| `--sim-rl` | 否 | 注册仿真强化学习任务产物 |
| `--verbose`, `-v` | 否 | 展示提交内容详情 |

**示例**:
```bash
# 普通训练产物：为已有模型新增版本
cloudrobo train register-output --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --save-mode NEW_VERSION --model-asset-id ma-1234 --version-name 0.0.2

# 普通训练产物：新建模型
cloudrobo train register-output --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 \
  --save-mode NEW_MODEL --model-name my-output --version-name 0.0.1

# 仿真强化学习任务产物
cloudrobo train register-output --task-id b8c9d0e1-f2a3-4567-bcde-678901234567 --sim-rl
```
