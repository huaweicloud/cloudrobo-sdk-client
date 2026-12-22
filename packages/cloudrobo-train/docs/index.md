# cloudrobo-train

模型训练模块，提供训练任务管理、仿真强化学习任务管理等功能。

## 功能特性

- 管理训练任务生命周期（创建、停止、草稿提交、续训、删除）
- 保存训练配置草稿
- 统计各状态任务数量
- 查看训练阶段、资源使用、日志、签名URL和事件
- 训练 checkpoint 查询与注册、训练产物注册（普通训练 / 仿真强化学习，支持延迟注册与异步轮询）
- 仿真强化学习任务全生命周期管理（创建、查询、更新、删除、停止、重启、克隆、监控、产物注册）
- 通过 SDK 或 CLI 操作；CLI 用 `--sim-rl` 开关在普通训练任务与仿真强化学习任务之间切换；克隆（`clone-task`）仅支持 SimRL

## 安装

```bash
pip install -e packages/cloudrobo-train
```

## 快速开始

### CLI

```bash
cloudrobo train create-task --config '{"name":"my-task","train_mode":"MODEL_TUNING","algorithm":{"algorithm_asset_id":"c1d2e3f4-a5b6-7890-cdef-901234567890"},"input_models":[{"model_asset_id":"a9b0c1d2-e3f4-5678-abcd-789012345678","model_name":"base-model","version_name":"v0.0.1"}],"datasets":[{"dataset_asset_id":"b0c1d2e3-f4a5-6789-bcde-890123456789"}],"output_models":[{"save_mode":"NEW_MODEL","model_name":"my-task-output"}],"spec":"Ascend: 1 * SNT9B2 | 24 vCPUs | 192 GiB"}'
```

### SDK

```python
from cloudrobo_train.client import TrainClient
from cloudrobo_core.sdk import Config, HttpClient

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
                "model_name": "base-model",
                "version_name": "v0.0.1",
            }
        ],
        "datasets": [{"dataset_asset_id": "b0c1d2e3-f4a5-6789-bcde-890123456789"}],
        "output_models": [{"save_mode": "NEW_MODEL", "model_name": "my-finetune-output"}],
        "spec": "Ascend: 1 * SNT9B2 | 24 vCPUs | 192 GiB",
    }
)
```

## 文档导航

- [CLI 命令详情](commands.md)
- [使用示例](examples.md)
- [测试说明](../../../tests/test_train_interfaces.py)（静态基线 + 可选 Live 接口测试）
