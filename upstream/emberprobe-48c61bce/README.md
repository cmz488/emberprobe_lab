# EmberProbe 上游最小增量补丁（v0.1 T11）

本目录仅在 `emberprobe_lab` 仓库中跟踪用于 v0.1 T11 联调验证的**最小上游增量补丁**、基线文件指纹清单与上游许可，不包含完整第三方仓库，亦未向上游仓库发单或推送。

## 构建版本与正式版差异

- **上游基线仓库**：`BakeSheep/EmberProbe-MCU-Flash-Debug`
- **上游基线提交**：`48c61bceabec9080f1e44303199e3cc0ba06beb1`
- **构建版本标识**：`EmberProbe v0.9.7 beta`（`package.json` 版本 `0.9.7`，源码非发布构建由 `src/buildInfo.js` 标识为 `v0.9.7 beta`）+ 补丁 `0001-t11-lab-independent-stream-subscription.patch`
- **基线指纹清单**：[baseline-manifest.json](./baseline-manifest.json)（记录 `48c61bce` 关键文件 SHA-256，校验只读基线副本身份）
- **与正式版差异**：
  1. 上游正式版及基线 `48c61bce` **不包含** `lab.subscribe`、`lab.pull`、`lab.history.query`、`lab.unsubscribe` 四个 Agent Bridge 方法，且不提供独立于 Live Watch 波形面板的增量订阅消费者。
  2. 本补丁在 `src/services/labStreamService.js` 新增独立订阅与有界增量续读服务，并在 `src/composition.js`、`src/mainViewProvider.js`、`src/services/agentRoutes.js`、`src/services/liveWatchController.js`、`src/services/batchedFrameDelivery.js`、`src/services/samplingSessionLauncher.js`、`src/services/chartHistoryFeed.js`、`src/services/elfViewController.js` 接入最小生命周期钩子。
  3. 本补丁完全沿用上游既有 `AgentBridge` 回环主机校验、Bearer 令牌鉴权、`AgentService` 工作区信任与 `skill` 通道退役校验、`FEATURES["lab.subscribe"] = "sampling"` 后端可用性校验及审计日志机制，未修改任何权限策略或新增凭据通道。

## 许可保留

上游代码采用 MIT License，原文完整保留于 [LICENSE](./LICENSE)（`Copyright (c) 2026 EmberProbe contributors`）。

## 从 Lab 仓库根目录完整复现步骤

以下命令均在 `emberprobe_lab` 仓库根目录执行，临时副本仅创建于 `/tmp`：

```bash
# 1. 拉取并检出只读上游基线 48c61bce 到临时目录
git clone https://github.com/BakeSheep/EmberProbe-MCU-Flash-Debug.git /tmp/ep-base-48c61bce
git -C /tmp/ep-base-48c61bce checkout 48c61bceabec9080f1e44303199e3cc0ba06beb1

# 2. 复制生成隔离开发副本并应用 T11 最小增量补丁
cp -a /tmp/ep-base-48c61bce /tmp/ep-dev-t11
git -C /tmp/ep-dev-t11 apply --check "$PWD/upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch"
git -C /tmp/ep-dev-t11 apply "$PWD/upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch"

# 3. 运行上游语法校验与零硬件单测（无需安装外部依赖或连接探针）
node /tmp/ep-dev-t11/scripts/run-tests.js --syntax
node /tmp/ep-dev-t11/test/agent-routes.test.js
node /tmp/ep-dev-t11/test/bridge-security.test.js
node /tmp/ep-dev-t11/test/test-helper-reuse.test.js
node /tmp/ep-dev-t11/test/lab-stream-service.test.js

# 4. 显式传入 --dev-dir 与 --base-dir 运行 Lab Python <-> 开发副本真实回环联调与基线指纹核验
uv run --locked python scripts/verify_upstream_t11.py \
  --dev-dir /tmp/ep-dev-t11 \
  --base-dir /tmp/ep-base-48c61bce

# 5. 通过环境变量执行完整 pytest（显式指定无效路径时测试会直接失败）
EMBERPROBE_UPSTREAM_DEV_DIR=/tmp/ep-dev-t11 \
EMBERPROBE_UPSTREAM_BASE_DIR=/tmp/ep-base-48c61bce \
  uv run --locked pytest tests/test_upstream_t11_integration.py -v
```

## 实测范围边界

本补丁仅完成无硬件开发副本的真实采样计划、真实样本解码与真实 Agent Bridge 授权路由验证；未调用真实 OpenOCD/probe-rs/XR-DAP 硬件，不使用真实凭据，不代表 A1/A5 真机验收已通过（真机原始样本核对与在线性能对照由后续 T13/T23 交付）。
