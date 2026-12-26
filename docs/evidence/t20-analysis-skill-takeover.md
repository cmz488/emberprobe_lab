# v0.1 T20 分析 Skill 任务接管与无 AI 结果导出验证证据

对应 Issue `#21`（验收关联 `A3`、`A4`；**本任务 PR 仅使用 `Refs #21`，不关闭 Issue**）。

> **真机验收与合流状态声明**：
> 1. 当前环境无真实 MCU、普通传感器与实机 EmberProbe 扩展，本记录全程在隔离测试工程、本地 `127.0.0.1` 无设备回环及本地上游 T11+T19 开发副本（加载真实路由与 MCP 工具定义，宿主侧以真实上游响应形状回环）下完成软件验证：`hardware_executed = false`、`hardware_verified = false`、`a3_hardware_status = "unverified"`、`a4_hardware_status = "unverified"`、`real_credentials_used = false`、`permissions_modified = false`。**模拟、回环与开发副本宿主回环联调绝不等于真实 MCU 实机验收，A3/A4 实机项另验。**
> 2. **已与最新 `main`（T16 / T18 / T19 / T21）正式合流**：本分支已合并最新 `origin/main`（`6516179`），完整保留并复用 T16 统一进程隔离后台任务管理（`background_tasks.py`、`_stream_task_runner.py`、`_task_worker.py`）、T18 执行边界权限与脱敏审计（`isolation.py`、`_backend_server.py`、`kernel_backend.py`）、T19 真实 EmberProbe MCP 工具入口（`mcp_bridge.py`）与 T21 离线重放与报告导出（`replay.py`、`_replay_worker.py`、`_offline_guard.py`、`cli.py` `replay`），不覆写 `main` 现有实现，不并存两套任务管理系统。

## 1. 实现与交付清单

- 分析 Skill 与人工无 AI 接管手册（对齐上游真实只读工具含 `debug_status`、T19 真实 MCP 工具与 T16/T18 统一 `emberlab tasks` / `emberlab audit` 语法，并明确标注 T18 通用任务仅在线可查的既有边界）：
  - [docs/design/emberprobe-lab/SKILL.md](../design/emberprobe-lab/SKILL.md)
  - [docs/design/emberprobe-lab/handover.md](../design/emberprobe-lab/handover.md)
- 只读变量查验模块（对齐上游真实响应形状与 `channels.toml`）：[src/emberlab/variable_inspection.py](../../src/emberlab/variable_inspection.py)
- 无 AI 结果导出模块（JSON / Markdown / CSV，离线/在线统一支持持久化流任务 `rolling`/`cumulative`/`snapshot` 与 T15 固化运行，含完整错误/过期/待确认/未实机告警列）：[src/emberlab/exporter.py](../../src/emberlab/exporter.py)
- CLI 增量挂载与统一 `tasks` 提示增强：[src/emberlab/_cli_takeover.py](../../src/emberlab/_cli_takeover.py)、[src/emberlab/cli.py](../../src/emberlab/cli.py)、[src/emberlab/__init__.py](../../src/emberlab/__init__.py)
- 端到端自动化测试与上游开发副本只读联调宿主：[tests/test_analysis_skill_takeover.py](../../tests/test_analysis_skill_takeover.py)、[scripts/upstream_t20_takeover_harness.cjs](../../scripts/upstream_t20_takeover_harness.cjs)
- 本地无设备回环 + 上游开发副本复演脚本与证据 JSON：[scripts/verify_task_takeover_t20.py](../../scripts/verify_task_takeover_t20.py)、[docs/evidence/t20-takeover-loopback.json](./t20-takeover-loopback.json)

## 2. 已验证软件场景（本地隔离工程 + 127.0.0.1 回环 + 上游开发副本真实路由回环）

| 验收条款 | 已验证可观察行为 | 结果 |
| --- | --- | --- |
| 变量只读查验（AC1） | `emberlab inspect-vars` 仅调用现有基线只读方法（`capabilities`、`variables.list`、`variables.read`、`watch.list`、`chart.panels.list`、`chart.history.status`、`sampling.status`、`debug.status`）：`active_session_id` 取自 `debug.status.session.id`（无活动调试会话时诚实返回 `null`，且与 `lab.subscribe` 流会话 ID 严格区分），`sampling_active` 取自 `sampling.status.running`（不伪造 `session` 或 `firmware`）；`variables.list` 按 `{start, count, nextStart}` 分页拉取全部 `symbols[]` 并去重（超上限显式告警不静默截断）；`variables.read` 完整解析 `values`、`partial`、`variableErrors` 与顶层 `warnings`，明确区分读取失败（`read_ok=false`）与未读取（`read_ok=null`），并以 `values` 中 `type`/`address` 作为元数据兜底；显式校验 `descriptor` 工作区归属并经 T18 脱敏 | 通过（回环与开发副本路由） |
| T19 MCP + T16/T18 统一任务提交与快照独立性（AC1 / AC2） | Agent 经 T19 `lab_status` / `lab_execute` / `lab_results` 按需启动工程后端并在持久化 Kernel 沉淀交互上下文；通过统一 T16/T18 `emberlab tasks --mode rolling|cumulative|snapshot` 提交进程隔离持久化流任务（`<workspace>/emberlab/runs/tasks/<task_id>/snapshot/code.py` SHA-256 与 `metadata.json` 固化），遵守 T18 守卫隔离 `.runtime` 凭据；`tasks --submit-script` 立即失败时返回非 0 退出码；原地修改原脚本提交 V2 后，旧任务 SHA-256 零变动并继续产出 `v1`，新任务产出 `v2` | 通过（回环与开发副本路由） |
| Agent 退出后人工无 AI 接管（AC2） | Agent 退出后，人工新 CLI 子进程经 `emberlab connect` 读取 Agent 留在持久化 Kernel 的上下文变量，执行 `emberlab restart` 重置 Kernel 后独立 T16 后台任务持续产出新窗口；经统一 `emberlab tasks --task-id <tid> --action pause|resume|stop` 独立控制单任务不影响兄弟任务与上游采样，已停止任务拒绝悄悄重启；损坏任务目录在 `emberlab tasks --json` 中显式暴露告警而不静默跳过 | 通过（回环与开发副本路由） |
| 报错、过期与跨会话确认（AC2 / AC3） | 脚本异常仅使目标任务转 `failed` 并保留异常堆栈与最后有效时间；长轮询超时触发 `is_stale=true` 且不伪造缺失数；`SESSION_CHANGED` 进入 `awaiting_reconfirm` 并拒收直接 `resume`；`confirm-recovery` 强制人工显式提供 `--expected-session-id`（固件变更时强制 `--expected-firmware`），缺失或失配统一返回明确 409 `RECOVERY_CONFIRMATION_REQUIRED`，核对确认后开启独立 `seg-002`（`silent_stitching_occurred=false`） | 通过（回环） |
| 无需 AI 导出与清晰告警（AC3） | 停机后完全离线调用 `emberlab export` 导出持久化流任务（`rolling`/`cumulative`/`snapshot`）与 T15 固化运行（Markdown / JSON / CSV，固定 `ai_used=false`、`hardware_verified=false`），三种格式均完整呈现 `TASK_ERROR` / `RUN_ERROR` / `STALE_DATA` / `AWAITING_RECONFIRM` / `DATA_DISCONTINUOUS_OR_MISSING` / `NO_VALID_RESULTS` / `HARDWARE_UNVERIFIED` 告警码与状态列，不自动执行脚本，拒绝 `.runtime` 与符号链接写入 | 通过（离线） |
| T18 通用隔离任务离线边界（如实核验） | 不带 `--mode` 的 T18 通用隔离任务在线提交与 `tasks --action get` 完成正常；后端停止后离线 `emberlab tasks` 不包含该任务且 `emberlab export --task-id` 明确返回 `INVALID_ARGUMENT`（不写产物文件），与 `main` 既有 `runs/tasks/<task_id>/metadata.json` 持久化边界完全一致，文档已如实说明 | 通过（本地） |
| 上游开发副本真实路由与 MCP 工具定义联调 | 在 `/tmp` 隔离工程只读加载本地开发副本真实 `AgentBridge`、`AgentService`、`createAgentRoutes`、`LabComputeService`、`agentSymbolList.listSymbols`、`src/agent/client.js` 与 `src/mcp/tools.js`（v0.9.7 beta），宿主侧以真实上游响应形状回环（无真实调试探针/MCU），端到端验证 `variables_list`（207 符号分页）→ `inspect-vars`（2 页全量拉取 + `debug.status` 独立会话 + `mystery.var` partial 失败检测）→ `lab_execute` → `lab_results` → 统一 `emberlab tasks` → 人工 `connect` / `stop` → 停机离线无 AI `export` | 通过（开发副本真实路由回环） |
| 双工程隔离、安全边界与 T21 兼容 | 双隔离工程任务互不串扰，越界脚本与敏感路径拒收，全部输出与落盘文件零 Bearer Token 泄漏；T21 `emberlab replay` 与离线重放测试全部保持通过 | 通过（本地） |

## 3. 明确列出的未验证证据与既有边界

以下项目尚未在本次交付中实测，不以本地回环、模拟或开发副本宿主回环联调替代：

1. **真实 MCU + 普通传感器实机在线验证（A3 / A4 实机项）**：尚未在真实 MCU、真实探针、VS Code 真实 EmberProbe 扩展与真实硬件会话下验证变量查询、关闭波形图表、退出外部 AI 对话后持续产出多窗口结果及物理断连/重刷固件的跨会话确认恢复（留待 T23 联合实机验收）。
2. **T18 通用隔离任务离线导出边界**：`main` 既有实现中不带 `--mode` 的通用任务仅写入扁平结果 JSON（`artifact_path` 可能与 `task_id` 不同），不写入 `runs/tasks/<task_id>/metadata.json`，因此仅工程后端在线时可查询/控制；需离线接管与无 AI 导出时使用持久化流任务（`--mode snapshot|rolling|cumulative`）或 T15 固化运行（`--run-id`）。

## 4. 复现命令

```bash
uv run --locked ruff check .
EMBERPROBE_UPSTREAM_T19_DEV_DIR=/tmp/ep-t19-coord.zykGMPj5/dev uv run --locked pytest -v tests/test_analysis_skill_takeover.py tests/test_offline_replay.py
uv run --locked python scripts/verify_task_takeover_t20.py --dev-dir /tmp/ep-t19-coord.zykGMPj5/dev --output docs/evidence/t20-takeover-loopback.json
uv run --locked pytest -q
uv run --locked python scripts/smoke_install_and_doctor.py --output /tmp/t20-smoke.json
```
