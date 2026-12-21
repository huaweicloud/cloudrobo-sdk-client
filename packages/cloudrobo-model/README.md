# hw-cloudrobo-model

CloudRobo 运维机离线模型包下载插件（`cloudrobo model-package`）。

## 组件构成

- `cloudrobo model-package download` / `revoke`（有网运维机 CLI，云端依赖懒加载）：
  - 复用 `hw-cloudrobo-core` 鉴权与 SSL 配置，请求 `POST /v1/robots/{robot_id}/model-packages`（自动携带 `Idempotency-Key`），并在下载开始前将签发响应缓存到 `.{output_dir}.download/issue_response.json`（`0600`），使预签名 URL 有效期内的重试直接复用缓存续传而不重复 POST 消耗 `robot_sn`。
  - 支持通过 OBS SDK 列出并依次下载 `obs://` 目录形式的 `asset_download_url`（同时兼容预签名归档 URL），并通过预签名 URL 断点续传下载 `so_download_url`（`lib/liblicense_runtime.so`）与 `wbbin_download_url`（`lib/device_whitebox.bin`）；执行 `Content-Length`/`Content-Range`、单段 `ETag` MD5、预签名 URL TTL 与 `checksum.bin` SHA-256 校验。
  - 在暂存目录剥离临时下载 URL、补齐 `robot_id`/`robot_sn`/`device_id`/`asset_id`/`version_id` 写入 `security/model_key_wrap.json` 并生成 `CHECKSUMS.json` v2，最后原子提交（失败自动回滚不留半成品）。
  - `cloudrobo model-package revoke`：调用 `POST /v1/robots/{robot_id}/model-packages/revoke` 吊销签发记录（仅供调试使用；正式环境需商务协商后调用）。

## 离线包目录与权限约定

```text
{output_dir}/
├── manifest.json                                    0644
├── CHECKSUMS.json                                   0644
├── security/model_key_wrap.json                     0600
├── lib/liblicense_runtime.so                        0700
├── lib/device_whitebox.bin                          0600
├── protected/<原逻辑路径>.enc                         0700 / 0600
├── include/                                         0644
├── resources/                                       0644
└── scripts/{start.sh,stop.sh}                       0755
```

## 云端 `POST /v1/robots/{robot_id}/model-packages` 返回体契约

```json
{
  "asset_download_url": "obs://cloudrobo-bucket/asset/<tenant>/<workspace>/<asset_id>/<version_id>/",
  "so_download_url": "https://obs.example.com/lib/liblicense_runtime.so?AccessKeyId=...&Expires=...&Signature=...",
  "wbbin_download_url": "https://obs.example.com/lib/device_whitebox.bin?AccessKeyId=...&Expires=...&Signature=...",
  "checksum": {
    "bin": "sha256:..."
  },
  "wb_ver": "26.1.0",
  "kdf": {
    "alg": "AES-256-GCM",
    "nonce_b64": "...",
    "ciphertext_b64": "...",
    "tag_b64": "...",
    "salt_b64": "...",
    "iterations": 10000
  },
  "expires_at": "2027-12-18 03:40:06",
  "encrypted_at": "2026-12-18 03:40:16",
  "issued_at": "2026-12-18 03:40:06",
  "user_id": "u-3f2a91c4",
  "tenant_id": "t-8c9d0e1f"
}
```

- **AAD 构造规范**：端侧与云端统一使用键名字母序（Java `TreeMap` / Python `json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False)`）序列化 10 个字段：`asset_id`, `device_id`, `encrypted_at`, `expires_at`, `issued_at`, `robot_id`, `robot_sn`, `tenant_id`, `user_id`, `version_id` 的 UTF-8 字节流。
