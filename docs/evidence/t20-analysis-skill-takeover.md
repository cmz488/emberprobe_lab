# v0.1 T20 分析 Skill 任务接管与无 AI 结果导出验证证据

对应 Issue `#21`（验收关联 `A3`、`A4`；**本任务 PR 仅使用 `Refs #21`，不关闭 Issue**）。

> **真机验收与合流状态声明**：
> 1. 当前环境无真实 MCU、普通传感器与实机 EmberProbe 扩展，本记录全程在隔离测试工程与本地 `127.0.0.1` 无设备回环下完成软件验证：`hardware_executed = false`、`hardware_verified = false`、`a3_hardware_status = "unverified"`、`a4_hardware_status = "unverified"`、`real_credentials_used = false`、`permissions_modified = false`。**模拟与回环绝不等于实测，A3/A4 实机项另验。**
> 2. **待合流状态说明**：T18（PR `#42`）、T16（统一快照/滚动/累积任务管理）与 T19（现有 EmberProbe MCP 转发接入）尚未合并到 `main`。本阶段基于已合并的 T14/T15/T17 完成分析 Skill、变量只读查验、后台任务接管原型、无 AI 导出与端到端回环验证供初审与 T16 参考；待 T16/T18/T19 合入后，T20 将统一复用 T16 同一任务管理、同一任务标识与权限校验并接入 T19 实际工具，绝不并存两套互不相通的任务管理或覆盖已有接口。

## 1. 实现与交付清单

- 分析 Skill 与人工无 AI 接管手册：
  - [docs/design/emberprobe-lab/SKILL.md](../design/emberprobe-lab/SKILL.md)
  - [docs/design/emberprobe-lab/handover.md](../design/emberprobe-lab/handover.md)
- 只读变量查验模块（复用上游现有只读方法 + `channels.toml`）：[src/emberlab/variable_inspection.py](../../src/emberlab/variable_inspection.py)
- 后台任务公开契约、托管引擎与后端路由：[src/emberlab/background_tasks.py](../../src/emberlab/background_tasks.py)、[src/emberlab/_task_manager.py](../../src/emberlab/_task_manager.py)、[src/emberlab/_backend_server.py](../../src/emberlab/_backend_server.py)
- 无 AI 结果导出模块（JSON / Markdown / CSV，含错误与过期明确提示）：[src/emberlab/exporter.py](../../src/emberlab/exporter.py)
- CLI 接管与导出子命令（`inspect-vars` / `tasks` / `export`）：[src/emberlab/_cli_takeover.py](../../src/emberlab/_cli_takeover.py)、[src/emberlab/cli.py](../../src/emberlab/cli.py)
- 端到端自动化测试：[tests/test_analysis_skill_takeover.py](../../tests/test_analysis_skill_takeover.py)
- 本地无设备回环复演脚本与证据 JSON：[scripts/verify_task_takeover_t20.py](../../scripts/verify_task_takeover_t20.py)、[docs/evidence/t20-takeover-loopback.json](./t20-takeover-loopback.json)

## 2. 已验证软件场景（本地隔离工程 + 127.0.0.1 回环）

| 验收条款 | 已验证可观察行为 | 结果 |
| --- | --- | --- |
| 变量只读查验（AC1） | `emberlab inspect-vars` 仅调用现有基线只读方法（`capabilities`、`variables.list`、`variables.read`、`watch.list`、`chart.panels.list`、`chart.history.status`、`sampling.status`），按上游真实响应形状解析（`watch.list` 的 `sidebar` + `chart.variables`、`chart.panels.list` 的 `focusedPanelId`/`panels`、`chart.history.status` 的 scope 级 `rows`/`firstTimestampMs`/`lastTimestampMs`/`variables` 与 `LIVE_PANEL_NOT_OPEN` 区分、`sampling.status` 的 `session.id` 且不伪造 `firmware`），显式校验 `descriptor` 工作区归属，对照 `channels.toml` 识别单位与确认状态、区分未观测与值为 0、对旧版无实时接口显式提示不可用并禁止 CSV 伪装 | 通过（回环） |
| 脚本提交与快照独立性（AC1 / AC2） | 提交 `rolling` / `cumulative` / `snapshot` 后台任务时立即固化 `snapshot/code.py`（SHA-256）与配置快照，服务端全量复核数值参数并在开流异常时关闭订阅；`tasks submit` 立即失败时返回非 0 退出码；原地修改原脚本提交 V2 后，旧任务 SHA-256 零变动并继续产出 `v1`，新任务产出 `v2` | 通过（回环） |
| Agent 退出后人工无 AI 接管（AC2） | Agent 独立子进程建立持久化 Kernel 上下文并提交并行任务后退出；人工新 CLI 子进程经 `status` / `connect` 读取 Agent 留下的交互变量，执行 `restart` 重置 Kernel 后独立后台任务持续产出新窗口；单独 `pause` / `resume` / `stop` 不影响兄弟任务与上游采样，已停止任务拒绝悄悄重启；损坏任务目录在 `tasks list` 中显式暴露告警而不静默跳过 | 通过（回环） |
| 报错、过期与跨会话确认（AC2 / AC3） | 脚本异常仅使目标任务转 `failed` 并保留异常堆栈与最后有效时间；长轮询超时触发 `is_stale=true` 且不伪造缺失数；`SESSION_CHANGED` 进入 `awaiting_reconfirm` 并拒收直接 `resume`；`confirm-recovery` 强制人工显式提供 `--expected-session`（固件变更时强制 `--expected-firmware`），缺失或失配统一返回明确 409 `RECOVERY_CONFIRMATION_REQUIRED`（绝不返回 500 `BACKEND_ERROR`），核对确认后开启独立 `seg-002`（`silent_stitching_occurred=false`） | 通过（回环） |
| 无需 AI 导出与清晰告警（AC3） | 停机后完全离线调用 `emberlab export` 导出后台任务与 T15 固化运行（Markdown / JSON / CSV，固定 `ai_used=false`、`hardware_verified=false`），JSON/Markdown/CSV 三种格式均完整呈现 `TASK_ERROR` / `RUN_ERROR` / `STALE_DATA` / `AWAITING_RECONFIRM` / `DATA_DISCONTINUOUS_OR_MISSING` / `NO_VALID_RESULTS` / `HARDWARE_UNVERIFIED` 告警码与状态列，不自动执行脚本，拒绝 `.runtime` 与符号链接写入 | 通过（离线） |
| 双工程隔离与安全边界 | 双隔离工程任务互不串扰，越界脚本与敏感路径拒收，全部输出与落盘文件零 Bearer Token 泄漏 | 通过（本地） |

## 3. 明确列出的未验证证据与待合流事项

以下项目尚未在本次交付中实测，不以本地回环或模拟结果替代：

1. **真实 MCU + 普通传感器实机在线验证（A3 / A4 实机项）**：尚未在真实 MCU、真实探针、VS Code 真实 EmberProbe 扩展与真实硬件会话下验证变量查询、关闭波形图表、退出外部 AI 对话后持续产出多窗口结果及物理断连/重刷固件的跨会话确认恢复（留待 T23 联合实机验收）。
2. **与 T16 / T18 / T19 的最终统一合流**：本 PR 阶段尚未接入 T18（PR `#42`）/ T16 统一任务管理接口及 T19 实际 EmberProbe MCP 工具转发；待上述前置合并后，将在同一 PR 或后续合流提交中迁移复用 T16 统一任务管理、同一任务标识、同一权限校验与 T19 真实 MCP 工具入口。

## 4. 复现命令

```bash
uv run --locked ruff check .
uv run --locked pytest -v tests/test_analysis_skill_takeover.py
uv run --locked python scripts/verify_task_takeover_t20.py --output docs/evidence/t20-takeover-loopback.json
uv run --locked pytest
```
