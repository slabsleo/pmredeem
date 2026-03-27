# Polymarket Redeem Script (Python)

使用 Polymarket 官方 Python SDK（`py-builder-relayer-client` + `py-builder-signing-sdk`）提交 `redeemPositions` 交易。

## 1. 安装

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

## 2. 配置

```bash
cp .env.example .env
```

必须配置：

- `POLY_PRIVATE_KEY`
- `POLY_BUILDER_KEY`
- `POLY_BUILDER_SECRET`
- `POLY_BUILDER_PASSPHRASE`

## 3. 执行

```bash
. .venv/bin/activate
python redeem.py
```

## 4. 说明

- 脚本默认 `POLY_WAIT_FOR_MINED=true`，会轮询直到 mined/confirmed 或失败。
- 如果你希望自动部署 Safe，可设置 `POLY_AUTO_DEPLOY_SAFE=true`。
- 大量仓位建议使用分批 redeem：`POLY_REDEEM_BATCH_SIZE`（默认 25）。
- 提交 relayer 交易支持自动重试（`POLY_EXECUTE_RETRIES` + `POLY_EXECUTE_RETRY_BACKOFF_SEC`），用于缓解偶发 TLS/网络抖动。
- 脚本会通过 `POLY_DATA_API_URL/positions?user=...` 拉取仓位并提取 `conditionId`。
- `user` 默认使用代理钱包（脚本内部通过 SDK 推导），也可用 `POLY_POSITIONS_USER_ADDRESS` 强制指定。
- 如需手动覆盖，可设置 `POLY_CONDITION_IDS`（逗号分隔，`0x` + 64 位十六进制）。
