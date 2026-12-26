# EmberProbe 上游最小增量补丁（v0.1 T19：复用现有 MCP 与 Bridge 提交 Lab 计算）

本目录仅在 `emberprobe_lab` 仓库中跟踪用于 v0.1 T19（Issue `#20`）联调验证的**最小上游增量补丁**、基线文件指纹清单与上游许可，不包含完整第三方仓库，亦未向上游仓库发单或推送。

## 构建版本与正式版差异

- **上游基线仓库**：`BakeSheep/EmberProbe-MCU-Flash-Debug`
- **上游基线提交**：`48c61bceabec9080f1e44303199e3cc0ba06beb1`
- **构建版本标识**：`EmberProbe v0.9.7 beta`（`package.json` `0.9.7`，源码非发布构建由 `src/buildInfo.js` 标识）+ 补丁 `0001-t19-mcp-lab-compute-forwarding.patch`
- **基线指纹清单**：[baseline-manifest.json](./baseline-manifest.json)（校验 13 个 `48c61bce` 基线文件 SHA-256）
- **与正式版差异**：
  1. 上游正式版及基线 `48c61bce` **不包含** `lab.status`、`lab.start`、`lab.execute`、`lab.results`、`lab.interrupt`、`lab.restart`、`lab.stop` 七个 Agent Bridge 计算转发路由及对应 MCP 工具（`lab_status`、`lab_start`、`lab_execute`、`lab_results`、`lab_interrupt`、`lab_restart`、`lab_stop`）。
  2. 本补丁不新增独立 MCP Server，仅在现有 EmberProbe MCP (`src/mcp/tools.js`、`src/agent/client.js`) 与 Agent Bridge (`src/services/agentRoutes.js`、`src/services/labComputeService.js`、`src/composition.js`、`src/mainViewProvider.js`) 增加可选 Lab 计算转发。
  3. 完整复用既有 `AgentBridge` 回环主机校验、Bearer 令牌鉴权、`AgentService` 工作区信任与 `skill` 通道退役校验、审计日志（不记录参数值与令牌）以及按工作区/实例路由机制；禁止通过参数覆盖目标工作区，禁止 `shell: true`。
  4. 未安装 `emberprobe-lab` 时，`LabComputeService` 优雅返回 `LAB_NOT_INSTALLED` 诊断错误，上游全部既有调试、变量查询与采样工具保持正常可用。

## 许可保留

上游代码采用 MIT License，原文完整保留于 [LICENSE](./LICENSE)（`Copyright (c) 2026 EmberProbe contributors`）。

## 从 Lab 仓库根目录完整复现步骤

以下命令均在 `emberprobe_lab` 仓库根目录执行，临时副本仅创建于 `/tmp`：

```bash
# 1. 拉取并检出只读上游基线 48c61bce 到临时目录
git clone https://github.com/BakeSheep/EmberProbe-MCU-Flash-Debug.git /tmp/ep-base-48c61bce
git -C /tmp/ep-base-48c61bce checkout 48c61bceabec9080f1e44303199e3cc0ba06beb1

# 2. 复制生成隔离开发副本并应用 T19 最小增量补丁
cp -a /tmp/ep-base-48c61bce /tmp/ep-dev-t19
git -C /tmp/ep-dev-t19 apply --check "$PWD/upstream/emberprobe-48c61bce-t19/0001-t19-mcp-lab-compute-forwarding.patch"
git -C /tmp/ep-dev-t19 apply "$PWD/upstream/emberprobe-48c61bce-t19/0001-t19-mcp-lab-compute-forwarding.patch"

# 3. 运行上游语法校验与零硬件单测
node /tmp/ep-dev-t19/scripts/run-tests.js --syntax
node /tmp/ep-dev-t19/test/lab-compute-service.test.js
node /tmp/ep-dev-t19/test/agent-routes.test.js
node /tmp/ep-dev-t19/test/bridge-security.test.js
node /tmp/ep-dev-t19/test/test-helper-reuse.test.js

# 4. 运行现有 EmberProbe MCP/Bridge <-> 真实 Lab 持久 Kernel 的本地回环联调验证
uv run --locked python scripts/verify_mcp_compute_t19.py \
  --dev-dir /tmp/ep-dev-t19 \
  --base-dir /tmp/ep-base-48c61bce \
  --output docs/evidence/t19-mcp-loopback.json

# 5. 运行完整 pytest（可附加环境变量强制执行开发副本回环集成）
EMBERPROBE_UPSTREAM_T19_DEV_DIR=/tmp/ep-dev-t19 \
EMBERPROBE_UPSTREAM_T19_BASE_DIR=/tmp/ep-base-48c61bce \
  uv run --locked pytest tests/test_mcp_compute_bridge.py tests/test_upstream_t19_mcp_integration.py -v
```

## 实测范围边界

本补丁与验证脚本全程在本地 `127.0.0.1` 回环与隔离测试工程内执行，**未调用真实 MCU 硬件、探针、真实凭据、真实用户服务或现有外部工程**；模拟与回环结果不等于真机在线计算实测，A3 实机连续采样在线分析验收留待 T23 硬件台架补齐。
