# v0.1 T19 通过现有 EmberProbe MCP 与 Bridge 提交计算验证记录

对应 Issue `#20`（验收关联 `A3`、`A4`；**本任务 PR 仅引用 `Refs #20`，不自动关闭 Issue**）。

> **真机验收状态声明**：本记录全程在隔离测试工程与本地 `127.0.0.1` 回环中执行软件与契约验证，**未调用任何真实 MCU 硬件、真实探针、真实凭据、其他工程或现有用户服务**：`hardware_executed = false`、`hardware_verified = false`、`real_credentials_used = false`、`permissions_modified = false`。**模拟与本地回环不等于真实硬件在线实测，A3/A4 真机项另验。**

## 1. 实现范围、构建版本与上游差异

| 项目 | 记录值 |
| --- | --- |
| Lab 侧实现入口 | [src/emberlab/mcp_bridge.py](../../src/emberlab/mcp_bridge.py)（公开导出 `dispatch_lab_bridge_call`、`EmberProbeMcpLabClient`、`evaluate_compute_bridge_capabilities`、`MCP_LAB_TOOL_CATALOG` 等）、`emberlab mcp-dispatch` 子命令（[src/emberlab/cli.py](../../src/emberlab/cli.py)） |
| 跨语言共享契约 | [src/emberlab/contracts/mcp_compute_v1/manifest.json](../../src/emberlab/contracts/mcp_compute_v1/manifest.json) 与 [compute_contract_cases.json](../../src/emberlab/contracts/mcp_compute_v1/compute_contract_cases.json) |
| 上游基线仓库与提交 | `BakeSheep/EmberProbe-MCU-Flash-Debug` @ `48c61bceabec9080f1e44303199e3cc0ba06beb1` |
| 上游开发构建标识 | `EmberProbe v0.9.7 beta`（`package.json` `0.9.7`）+ 最小增量补丁 [0001-t19-mcp-lab-compute-forwarding.patch](../../upstream/emberprobe-48c61bce-t19/0001-t19-mcp-lab-compute-forwarding.patch) |
| 上游许可与指纹 | [LICENSE](../../upstream/emberprobe-48c61bce-t19/LICENSE)（MIT License）、[baseline-manifest.json](../../upstream/emberprobe-48c61bce-t19/baseline-manifest.json)（校验 13 个基线文件 SHA-256） |
| 与上游正式版差异 | 上游正式版及基线 `48c61bce` 均**不包含** `lab_status`、`lab_start`、`lab_execute`、`lab_results`、`lab_interrupt`、`lab_restart`、`lab_stop` 七个 MCP 工具及对应 Bridge 计算转发路由（`lab.status` 等）；不新增独立 MCP Server，亦未向上游发单或推送 |
| 验证来源区分 | **GitHub CI（Linux / Windows）**：执行 `ruff check .`、全量 `pytest`（含 `tests/test_mcp_compute_bridge.py` 真实 `127.0.0.1` Bridge 回环 + 真实 `emberlab mcp-dispatch` + 真实持久化 Kernel + 人工 CLI 接管 + 双工程隔离 + 未安装降级，及 `tests/test_upstream_t19_mcp_integration.py` 补丁/许可/指纹/证据一致性检查）与 `smoke_install_and_doctor.py`。<br>**本地隔离开发副本回环（`verification_origin = "local_dev_copy_loopback"`）**：先核验 `48c61bce` 只读基线指纹并在 `/tmp` 临时副本验证补丁零冲突应用，再运行上游真实 `AgentBridge` + `AgentService` + `createAgentRoutes` + `LabComputeService` + `src/agent/client.js` + `src/mcp/tools.js` + `src/mcp/results.js` 与真实 `emberlab` 持久 Kernel 联调 |

## 2. 验收矩阵核对（无硬件本地回环）

结构化开发副本回环证据见 [t19-mcp-loopback.json](./t19-mcp-loopback.json)。

| 验收条目 | 验证动作与关键断言 | 结果 |
| --- | --- | --- |
| 沿用现有 EmberProbe MCP 和 Bridge 在授权工程按需启动 Lab | 复用 `AgentBridge` 回环校验、Bearer Token 鉴权（401 `UNAUTHORIZED`）、工作区信任（`WORKSPACE_UNTRUSTED`）与退役 `skill` 通道拦截（`AGENT_SKILLS_RETIRED`）；未初始化目录拒收 `PROJECT_NOT_AUTHORIZED` 且不落盘；授权工程 `lab_status` 只读返回 `stopped` 不启动；`lab_execute` 默认 `autoStart=true` 触发按需启动（`auto_started=true`），`autoStart=false` 返回 `BACKEND_NOT_RUNNING` | 通过（本地回环） |
| 提交片段与脚本，返回可追踪的执行标识、摘要、产物与错误 | 片段与正式脚本（含录制数据输入与 Matplotlib 静态图）均在持久化 Kernel 固化运行，返回 `run_id`、`execution_id`、`summary`、`stdout_preview`（超长截断且完整日志存 `logs/stdout.txt`）、`custom_result`、`input` 摘要、`artifacts`（代码/配置/依赖/Parquet/日志/图表引用）与结构化 `error`（`ZeroDivisionError` 含回溯）；越界脚本/输入、参数覆盖 `workspace` 及 `code`/`scriptPath` 冲突均在按需启动前被拒；人工无 AI 通过 `emberlab connect` 与 `emberlab runs` 接管共享同一内核变量与固化记录，原地修改脚本不改动旧运行快照 SHA-256；`lab_results` 停机后仍离线只读可用 | 通过（本地回环） |
| 中断、重置和关闭仅影响选中工程，未安装 Lab 时上游功能可用 | 双工程（`proj_alpha`、`proj_beta`）通过独立注册表实例并行运行：`lab_interrupt` 仅中断 `proj_alpha` 阻塞计算并保留其交互变量；`lab_restart` 仅递增 `proj_alpha` 内核代次并清空其变量；`lab_stop` 仅停止 `proj_alpha` 并清理 `.runtime/backend.json`，全程 `proj_beta` 的后端、内核 PID、代次与变量零受扰；未安装 Lab 时返回结构化 `LAB_NOT_INSTALLED`（`upstreamAvailable=true`），上游 `capabilities`、`config_get`、`variables_list`、`sampling_status` 全部正常可用；审计日志与响应均不泄露任何令牌或代码参数 | 通过（本地回环） |

## 3. 明确列出的未验证证据（模拟不等于实测）

以下项目尚未在本次交付中实测，不以无硬件回环或契约夹具替代：

1. **真实 MCU 硬件与真实 VS Code 宿主中的 EmberProbe MCP 端到端联调（A3/A4 实机项）**：本票未连接真实探针、MCU、真实传感器或运行中的用户 VS Code 扩展，未实测真实采样持续进行期间经外部 MCP 客户端（如 Codex/Claude/Cursor）调用 `lab_execute` 在采样结束前连续输出多窗口更新。
2. **后台并行任务 MCP 工具转发（`lab_tasks` / `lab_task_control`）与分析 Skill 接管**：依赖 T16（Issue `#17`）后台任务管理器合并后，在 T20（Issue `#21`）中完成任务控制与 Skill 工作流端到端联调。
3. **跨平台真实桌面客户端验收与性能基线**：GitHub Actions 在 Linux/Windows 上验证无硬件回环与 CLI 跨进程测试；真实 MCU 台架上的吞吐、延迟与资源隔离基准留待 T23（Issue `#24`）及 T24（Issue `#25`）汇总签收。

## 4. 复现命令

```bash
uv run --locked ruff check .
uv run --locked pytest -v tests/test_mcp_compute_bridge.py tests/test_upstream_t19_mcp_integration.py
uv run --locked pytest
uv run --locked python scripts/smoke_install_and_doctor.py --output /tmp/t19-smoke.json

# 本地使用只读 48c61bce 副本与应用 T19 补丁后的开发副本执行真实上游模块回环验证
EMBERPROBE_UPSTREAM_T19_DEV_DIR=/tmp/ep-dev-t19 \
EMBERPROBE_UPSTREAM_T19_BASE_DIR=/tmp/ep-base-48c61bce \
  uv run --locked pytest tests/test_upstream_t19_mcp_integration.py -v
```
