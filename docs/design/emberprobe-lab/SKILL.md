---
name: emberprobe-lab
description: 指导 AI Agent 使用现有 EmberProbe 工具与 EmberProbe Lab 查验变量、编写并提交分析脚本、查询与控制后台分析任务，并在退出前将上下文无损交接给人工继续控制与无 AI 导出结果。
---

# EmberProbe Lab 在线分析与任务接管 Skill 规范

本 Skill 指导外部 AI Agent 在**已授权工程**内完成“只读查验变量 → 编写并提交分析脚本 → 查询后台任务与结果 → 向人工交接上下文”的完整工作流，确保 Agent 退出后人工无需 AI 即可连接同一工程、查看上下文、独立控制任务并导出带明确错误/过期提示的结果。

> **权限与实机红线**：
> - 严禁修改未授权工程、访问 `emberlab/.runtime/` 凭据文件或泄漏任何 Bearer Token。
> - 严禁未经人工确认执行硬件写入（`variables.write`）、修改 MCU 固件或篡改上游采样配置。
> - 严禁使用 `variables.exportCsv` / `variables.sample` 轮询伪装实时订阅流。
> - 模拟源、契约夹具与本地 `127.0.0.1` 回环验证**绝不等于真实 MCU 实机验收通过**，任何无实机条件的结论必须明确列出未验证项。

## 1. 标准工作流

### 第 1 步：检查工程环境并只读查验变量

1. 先核对目标工作区已通过 `emberlab init` 初始化，必要时执行 `emberlab doctor <workspace> --json` 检查 Python、依赖与工作区连接。
2. 仅通过现有只读工具查验变量与采样状态（对应上游 Bridge 基线只读方法 `capabilities`、`variables.list`、`variables.read`、`watch.list`、`chart.panels.list`、`chart.history.status`、`sampling.status`，或通过 CLI / SDK 统一入口）：
   ```bash
   emberlab inspect-vars <workspace> --json
   ```
3. 对照工程 `<workspace>/emberlab/channels.toml` 核验每个变量的物理含义、单位、换算（`scale`、`offset`）与确认状态（`confirmation_status`）：
   - 未知单位保持未知，**严禁仅凭变量名猜测单位或物理量纲**；
   - 根据 `has_history` 与 `earliest_available_time` 区分“从未观测”与“测量值为 0”；
   - 检查 `realtime_capable` 字段：若上游 Bridge 缺少拟议实时订阅方法，显式报告实时能力不可用，仅允许离线录制快照分析，禁止静默降级为反复导出 CSV。

### 第 2 步：在授权工程内编写脚本并沉淀可接管上下文

1. 如需快速探索中间量，使用持久化 Kernel（`emberlab connect <workspace> -c '...'` 或 `emberlab submit <workspace> -c '...'`）执行临时代码片段，并在命名空间中留下命名清晰、便于人工复查的上下文变量（如目标通道、基线统计与假设摘要）。
2. 将正式分析逻辑写入当前工程 `<workspace>/emberlab/scripts/<name>.py`。实时后台任务脚本需定义标准入口函数：
   ```python
   def analyze(window, state, config):
       """处理单个冻结不可变窗口，返回可 JSON 序列化的指标字典。"""
       ...
   ```
   - `rolling` 模式每次窗口传入独立 `state`；
   - `cumulative` 模式在当前任务运行内保持隔离 `state`，不受交互 Kernel 变量改写或 Kernel 重置影响；
   - `snapshot` 模式支持 `analyze(...)` 或在脚本中给 `RESULT` 赋值。

### 第 3 步：提交后台分析任务（固化提交时刻快照）

1. 通过工程后端提交独立后台任务（按需 `--auto-start` 启动后端与持久化 Kernel）：
   ```bash
   emberlab tasks submit <workspace> \
     -s emberlab/scripts/<name>.py \
     --mode rolling \
     --channels <var_or_channel> \
     --policy latest \
     --batch-size 1 \
     --window-size 20 \
     --stale-after 5.0 \
     --auto-start --json
   ```
   离线录制快照分析则传入 `--mode snapshot --input emberlab/<recording>.json`。
2. 提交瞬间会自动将脚本源码与配置固化至 `<workspace>/emberlab/tasks/<task_id>/snapshot/` 并记录 SHA-256。后续在编辑器修改原脚本文件不会影响已提交任务的执行逻辑。

### 第 4 步：查询后台任务状态与窗口结果（仅读摘要与引用）

1. 通过任务接口轮询状态与摘要，**避免将全量原始高频样本直接塞入对话上下文**：
   ```bash
   emberlab status <workspace> --json
   emberlab tasks list <workspace> --json
   emberlab tasks show <workspace> --task-id <task_id> --json
   emberlab tasks results <workspace> --task-id <task_id> --limit 10 --json
   ```
2. 每次汇报必须同时核对三类正交信息：
   - **任务执行状态**（`running` / `paused` / `awaiting_reconfirm` / `stopped` / `completed` / `failed`）；
   - **数据质量与新鲜度**（`quality_flags`、`coverage`、`is_stale`、`stale_reason`、`last_valid_sample_time`、`last_valid_result_at`、`skipped_ranges`、`backlog`）；
   - **错误与分段边界**（`error` / `last_error`、`segment_id`、`pending_confirmation`）。

### 第 5 步：输出标准交接单并退出

Agent 退出对话或断开进程不会停止工程后端、持久化 Kernel 与独立后台任务。退出前必须向人工输出包含以下要素的交接单（详见 [handover.md](handover.md)）：

1. **工程与运行时标识**：授权工作区路径、`backend_id`、`kernel_id`（代次）、活动会话与固件信息。
2. **Kernel 交互上下文**：已留在持久化 Kernel 中的关键变量/函数名，以及人工连接命令 `emberlab connect <workspace>`。
3. **后台任务清单**：每个 `task_id`、模式/策略、当前状态、原脚本路径、固化快照 SHA-256、已产出结果数及当前是否存在错误/过期/待确认恢复。
4. **人工独立控制与无 AI 导出命令**：直接给出可复制执行的 `emberlab tasks show|results|pause|resume|confirm-recovery|stop` 与 `emberlab export` 命令。
5. **限制与未验证证据声明**：明确列出缺测、未知单位、过期/错误提示及未实机验证项。

## 2. 错误、过期与跨会话处置准则

| 情形 | 可观察特征 | 强制处置要求 |
| --- | --- | --- |
| 脚本执行异常 | `state == "failed"`，`error` 含异常类型与堆栈 | 仅影响该任务，保留此前有效结果与 `last_valid_sample_time`；如实报告错误，不覆盖终态 |
| 数据停更或超时过期 | `is_stale == true` 或 `quality_flags` 含 `"stale"` | 明确展示 `stale_reason` 与最后有效时间，禁止把过期结果当作当前有效结论；超时不伪造缺失样本数 |
| 断连、会话或固件切换 | `state == "awaiting_reconfirm"`，`pending_confirmation != null` | 禁止静默拼接旧段与新段，禁止直接 `resume`；须由人工核对新旧会话/固件后执行 `confirm-recovery` 开启新分段 |
| 缺口或积压跳过 | `skipped_ranges` 非空或 `quality_flags` 含 `"discontinuous"` / `"missing"` | 按策略记录跳过范围或补读审计，未知缺失样本数保留 `null`（未知） |
| 离线或后端停止 | 后端已停止，无 AI 参与 | 人工仍可只读运行 `emberlab tasks list|show|results`、`emberlab runs` 与 `emberlab export` 导出全部结果与错误/过期提示，且绝不自动执行代码 |
