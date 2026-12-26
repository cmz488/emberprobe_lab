---
name: emberprobe-lab
description: 指导 AI Agent 使用现有 EmberProbe MCP 工具与 EmberProbe Lab 统一任务系统查验变量、编写并提交分析脚本、查询与控制隔离后台任务，并在退出前将上下文无损交接给人工继续控制与无 AI 导出结果。
---

# EmberProbe Lab 在线分析与任务接管 Skill 规范

本 Skill 指导外部 AI Agent 在**已授权工程**内复用现有 EmberProbe MCP 工具、T16/T18 统一进程隔离后台任务系统与 T15 固化运行能力，完成“只读查验变量 → 编写并提交分析脚本 → 查询后台任务与结果 → 向人工交接上下文”的完整工作流。Agent 退出后，人工无需 AI 即可连接同一工程、查看持久化 Kernel 上下文、独立控制任务并导出带明确错误/过期提示的结果。

> **权限与实机红线**：
> - 严禁修改未授权工程、访问 `emberlab/.runtime/` 凭据文件、绕过 T18 路径/资源边界或泄漏任何 Bearer Token。
> - 严禁未经人工确认执行硬件写入（`variables_write`）、修改 MCU 固件或篡改上游采样配置。
> - 严禁使用 `variables_export_csv` / `variables_sample` 轮询伪装实时订阅流。
> - 模拟源、契约夹具与本地 `127.0.0.1` 回环验证**绝不等于真实 MCU 实机验收通过**，任何无实机条件的结论必须明确列出未验证项。

## 1. 复用工具清单（零独立 MCP Server）

1. **现有 EmberProbe 上游只读工具**：
   - `variables_list`（`variables.list`）：按 `{start, count, nextStart}` 分页列出 ELF/目标 `symbols[]` 符号及类型/地址；
   - `variables_read`（`variables.read`）：只读获取当前瞬时值、解析 `partial` / `variableErrors` 失败项与顶层 `warnings`，明确区分读取失败与未读取；
   - `watch_list`（`watch.list`）：读取侧栏 `sidebar` 与图表 `chart.variables` 观察列表；
   - `chart_panels_list`（`chart.panels.list`）：查询焦点与就绪图表面板元数据；
   - `chart_history_status`（`chart.history.status`）：读取 scope 级归档行数与起止毫秒时间戳（区分 `LIVE_PANEL_NOT_OPEN`）；
   - `sampling_status`（`sampling.status`）：查询采样运行态与模式（不含调试会话或固件字段，不伪造）；
   - `debug_status`（`debug.status`）：查询活动调试会话 `session.id` 与运行/暂停态（无活动调试会话时诚实返回 `null`）。
2. **T19 复用 EmberProbe MCP 的 Lab 计算工具**（`toolset: "lab"`）：
   - `lab_status`（只读查询后端与持久化 Kernel 状态，不自动启动）；
   - `lab_start`（手动或幂等启动授权工程后端）；
   - `lab_execute`（默认按需启动，在持久化 Kernel 提交代码片段 `code` 或工程内脚本 `scriptPath`，固化运行快照并返回可追踪 `run_id` / `execution_id` / 摘要 / 产物 / 错误）；
   - `lab_results`（只读查询运行摘要列表或单次固化运行详情，离线可读）；
   - `lab_interrupt` / `lab_restart` / `lab_stop`（仅作用于选中工程）。
3. **统一 Lab SDK / CLI 入口（Agent 与人工共享同一 T16/T18 服务与任务空间）**：
   - 只读变量查验：`emberlab inspect-vars <workspace> --json`（合并上游只读工具与 `emberlab/channels.toml`）；
   - 统一后台任务：`emberlab tasks <workspace> ...` / `emberlab.submit_background_task(...)` / `emberlab.list_background_tasks(...)` / `emberlab.get_background_task(...)` / `emberlab.get_background_task_results(...)`（需要离线查看与无 AI 导出时务必指定 `--mode snapshot|rolling|cumulative`）；
   - 无 AI 结果导出：`emberlab export <workspace> (--task-id <tid> | --run-id <rid>) --format markdown|json|csv -o <path>`（离线覆盖持久化流任务 `rolling`/`cumulative`/`snapshot` 与 T15 固化运行）；
   - 脱敏安全审计：`emberlab audit <workspace>`。

## 2. 标准工作流

### 第 1 步：核查工程状态并只读查验变量

1. 调用 `lab_status` 检查授权工程后端与持久化 Kernel 状态；必要时提示开发者先执行 `emberlab init` / `emberlab doctor`。
2. **调用现有只读工具（`variables_list`、`variables_read`、`watch_list`、`chart_panels_list`、`chart_history_status`、`sampling_status`、`debug_status`）或运行**：
   ```bash
   emberlab inspect-vars <workspace> --json
   ```
3. 对照 `<workspace>/emberlab/channels.toml` 核验单位、物理量、换算（`scale`、`offset`）与 `confirmation_status`：
   - 未知单位保持未知，**严禁仅凭变量名猜测单位或物理量纲**；
   - 结合 `has_history` 与 `earliest_available_time` 区分“从未观测”与“测量值为 0”；
   - 若上游返回 `LIVE_PANEL_NOT_OPEN`，明确说明焦点图表面板未打开，不误判为无法独立订阅；
   - 若 `realtime_capable=false`，显式报告实时订阅不可用，仅使用离线录制快照分析，禁止反复 CSV 导出伪装实时流。

### 第 2 步：编写工程内脚本并在持久化 Kernel 建立可接管上下文

1. 在授权工程 `<workspace>/emberlab/scripts/<name>.py` 编写正式分析脚本。T16 流式后台任务脚本定义标准入口函数：
   ```python
   def analyze(window, state, config):
       """处理单个冻结不可变窗口，返回可 JSON 序列化的指标字典。"""
       ...
   ```
   - `snapshot`：固定范围/录制快照执行一次；
   - `rolling`：按最近 `window_size` 冻结滚动窗口持续更新，每次传入独立 `state`；
   - `cumulative`：在同一分段内维护隔离累计 `state`，跨会话恢复开启新分段时自动重置，绝不静默拼接。
2. 通过 `lab_execute` 提交探索代码片段或正式脚本，在持久化 Kernel 留下清晰的上下文变量（如分析假设、目标通道、基线参数、提交的 `task_id`），便于人工随后执行 `emberlab connect <workspace>` 直接接续。

### 第 3 步：提交 T16/T18 统一进程隔离后台任务

1. 按 T18 隔离边界，持久化 Kernel 内的代码受运行期守卫约束且不可读取 `.runtime/backend.json` 凭据，因此后台流式任务统一在宿主机侧通过 CLI 或 SDK 提交（提交后可在 `lab_execute` 中登记 `handed_off_tasks` 变量供人工 `connect` 查阅）：
   ```bash
   emberlab tasks <workspace> \
     --submit-script emberlab/scripts/<name>.py \
     --mode rolling \
     --channels motor.speed \
     --gap-policy latest \
     --batch-size 1 \
     --window-size 20 \
     --stale-after 5.0 \
     --auto-start --json
   ```
   离线录制分析则传入 `--mode snapshot --input emberlab/<recording>.json`。
2. 提交**持久化流任务**（`--mode rolling|cumulative|snapshot`）瞬间会在 `<workspace>/emberlab/runs/tasks/<task_id>/snapshot/` 原子固化 `code.py`（SHA-256）、`config.json`、`lab.toml`、`channels.toml` 与 `metadata.json`，并在 T18 进程隔离子进程（含资源配额与 audit hook）中独立运行；后续原地编辑脚本或重置 Kernel 均不影响正在运行的旧任务。
   > **与 T18 通用隔离任务的边界**：不带 `--mode` 的通用任务仅在工程后端在线期间可经 `emberlab tasks` 查询/控制，其落盘产物为扁平结果 JSON（`artifact_path` 自动生成的文件名可能与 `task_id` 不同），不生成 `runs/tasks/<task_id>/metadata.json` 目录，后端停止后不可离线列表或经 `emberlab export --task-id` 导出。需要离线交接与无 AI 导出时，请使用 `--mode snapshot|rolling|cumulative` 或 T15 `emberlab submit` 固化运行。

### 第 4 步：查询后台任务状态、窗口结果与固化运行摘要

1. 通过 `lab_results` 查询固化运行摘要与产物引用，通过统一任务接口（`emberlab tasks <workspace> --task-id <tid> --action get|results --json` 或 `emberlab.get_background_task` / `get_background_task_results`）读取任务摘要与窗口指标，**不将全量高频原始样本灌入对话上下文**。
2. 每次汇报必须正交核对：
   - **任务执行状态**：`running` / `paused` / `awaiting_reconfirm` / `stopped` / `completed` / `failed`；
   - **数据质量与新鲜度**：`quality_flags`、`coverage`、`is_stale`、`stale_reason`、`last_valid_sample_time`、`last_valid_result_at`、`skipped_ranges`、`backlog`；
   - **错误与分段边界**：`error` / `last_error`、`segment_id`、`pending_confirmation`。

### 第 5 步：输出标准交接单并退出

Agent 退出对话或断开连接不会停止工程后端、持久化 Kernel 与 T16/T18 独立后台任务。退出前必须向人工输出包含以下要素的交接单（详见 [handover.md](handover.md)）：

1. **工程与运行时标识**：授权工作区路径、`backend_id`、`kernel_id`（代次）、活动会话与固件信息。
2. **Kernel 交互上下文**：已留在持久化 Kernel 中的关键变量/函数名，以及连接命令 `emberlab connect <workspace>`。
3. **统一后台任务清单**：每个 `task_id`、模式/策略、当前状态、原脚本路径、固化快照 SHA-256、已产出结果数及是否存在错误/过期/待确认。
4. **人工独立控制与无 AI 导出命令**：直接给出可复制执行的 `emberlab tasks` 控制命令与 `emberlab export` 导出命令。
5. **限制与未验证证据声明**：明确列出缺测、未知单位、过期/错误提示及未实机验证项。

## 3. 错误、过期与跨会话处置准则

| 情形 | 可观察特征 | 强制处置要求 |
| --- | --- | --- |
| 脚本执行异常 | `state == "failed"`，`error` 含脱敏异常类型与堆栈 | 仅影响该任务，保留此前有效结果与 `last_valid_sample_time`；如实报告错误，不覆盖终态 |
| 数据停更或超时过期 | `is_stale == true` 或 `quality_flags` 含 `"stale"` | 明确展示 `stale_reason` 与最后有效时间，禁止把过期结果当作当前有效结论；超时不伪造缺失样本数 |
| 断连、会话或固件切换 | `state == "awaiting_reconfirm"`，`pending_confirmation != null` | 禁止静默拼接旧段与新段，禁止直接 `resume`；须由人工核对后显式提供 `--expected-session-id`（固件变更时附 `--expected-firmware`）执行 `--action confirm-recovery` |
| 缺口或积压跳过 | `skipped_ranges` 非空或 `quality_flags` 含 `"discontinuous"` / `"missing"` | 按策略记录跳过范围或补读审计，未知缺失样本数保留 `null`（未知） |
| 离线或后端停止 | 后端已停止，无 AI 参与 | 人工仍可只读运行 `emberlab tasks <ws>`、`emberlab runs <ws>` 与 `emberlab export` 导出全部持久化流任务（`rolling`/`cumulative`/`snapshot`）与 T15 固化运行及错误/过期提示，绝不自动执行代码（T18 不带 `--mode` 的通用隔离任务仅在线可查，停机后明确报任务记录不存在） |
