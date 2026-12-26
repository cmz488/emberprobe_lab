# EmberProbe Lab 人工无 AI 接管与结果导出手册

本文档配套 [SKILL.md](SKILL.md)，约定 AI Agent 退出后开发者**完全不使用 AI** 即可连接同一工程、查看持久化 Kernel 上下文、独立控制 T16/T18 统一后台任务并导出可复核结果的操作契约。

## 1. Agent 退出后的标准接管步骤

### 1.1 查看工程后端、Kernel、后台任务与审计总览

```bash
emberlab status <workspace>
emberlab tasks <workspace>
emberlab audit <workspace> --limit 20
```

- `emberlab status` 显示后端 PID、持久化 Kernel 代次与状态。
- `emberlab tasks <workspace>` 在线时列出工程全部隔离后台任务（含 T16 持久化流任务与 T18 在线通用任务）；后端停止后离线列出所有持久化流任务（`rolling`/`cumulative`/`snapshot`）。对存在错误、过期或待确认恢复的任务直接标注 `【错误】`、`【过期】`、`【待确认】`，损坏任务目录同样显式报错而不静默隐藏。
- **边界说明**：不带 `--mode` 提交的 T18 通用隔离任务仅在工程后端在线期间可查询/控制，其产物为扁平 JSON 文件（`artifact_path` 自动生成的文件名可能与 `task_id` 不同），不写入 `<task_id>/metadata.json`，后端停止后不会出现在离线任务列表且不可经 `emberlab export --task-id` 离线导出；需离线接管与无 AI 导出时请使用 `--mode snapshot|rolling|cumulative` 或 T15 固化运行（`--run-id`）。

### 1.2 连接同一持久化 Kernel 查看交互上下文

```bash
# 进入交互式终端（退出不停止后端与后台任务）
emberlab connect <workspace>

# 或单次查看 Agent 经 lab_execute 留下的上下文变量
emberlab connect <workspace> -c "print(sorted(k for k in globals() if not k.startswith('_')))"
```

- 中断失控前台计算：`emberlab interrupt <workspace>`（保留交互变量与独立后台任务）。
- 重置持久化 Kernel：`emberlab restart <workspace>`（清空交互变量，保留工程后端与独立后台任务）。

### 1.3 独立控制后台任务与编辑新版本脚本

```bash
# 查看单个任务完整状态、代码快照 SHA-256、质量、过期与错误详情
emberlab tasks <workspace> --task-id <task_id> --action get

# 查看窗口分析结果历史
emberlab tasks <workspace> --task-id <task_id> --action results --limit 20

# 仅暂停/恢复/停止指定任务（不影响工程内其他并行任务与上游采样）
emberlab tasks <workspace> --task-id <task_id> --action pause --reason "人工检查中间波形"
emberlab tasks <workspace> --task-id <task_id> --action resume
emberlab tasks <workspace> --task-id <task_id> --action stop --reason "采样观察完毕"

# 编辑原脚本后提交新任务（旧任务继续保留旧代码快照，绝不被改写）
emberlab tasks <workspace> \
  --submit-script emberlab/scripts/rolling_monitor.py \
  --mode rolling \
  --channels motor.speed
```

### 1.4 断连、会话切换或固件变更后的人工确认恢复

当任务因断连、会话切换、固件变更或历史清空进入 `awaiting_reconfirm` 时，直接 `--action resume` 会被系统拒绝（409 `RECOVERY_CONFIRMATION_REQUIRED`）。人工核对 `--action get` 中的 `pending_confirmation` 后，显式提供 `--expected-session-id`（固件变更时同时提供 `--expected-firmware`）确认开启独立新分段：

```bash
emberlab tasks <workspace> \
  --task-id <task_id> \
  --action confirm-recovery \
  --confirmed-by <确认人姓名> \
  --expected-session-id <新会话ID> \
  --expected-firmware <新固件版本> \
  --note "已核对新会话边界，开启独立分段"
```

确认后旧分段封闭、开启独立新分段（`silent_stitching_occurred=false`），`cumulative` 任务自动重置分段累计范围与隔离状态，旧段与新段结果互不拼接。

## 2. 无需 AI 导出结果（在线与离线通用）

即使工程后端已经停止（`emberlab stop <workspace>`），人工仍可脱离 AI 与实时设备直接导出**持久化流任务**（`--mode rolling|cumulative|snapshot`，落盘于 `emberlab/runs/tasks/<task_id>/metadata.json`）或 **T15 固化运行记录**（`--run-id`）；导出严格只读、绝不自动执行脚本，元数据固定声明 `ai_used=false`、`hardware_verified=false`。不带 `--mode` 的 T18 通用隔离任务仅在线可查且产物为扁平 JSON，后端停止后调用 `emberlab export --task-id` 会明确返回 `INVALID_ARGUMENT`（后台任务记录不存在）：

```bash
# 导出后台任务为中文 Markdown 报告（含顶部告警、窗口表、错误堆栈与事件轨迹）
emberlab export <workspace> --task-id <task_id> --format markdown --output /tmp/report.md

# 导出后台任务为结构化 JSON 或 CSV 表格
emberlab export <workspace> --task-id <task_id> --format json --output /tmp/report.json
emberlab export <workspace> --task-id <task_id> --format csv --output /tmp/report.csv

# 导出 T15 固化运行记录
emberlab export <workspace> --run-id <run_id> --format markdown --output /tmp/run_report.md
```

## 3. 导出告警契约（错误与过期数据明确提示）

所有导出格式（JSON `alerts[]`、Markdown 顶部告警区块、CSV `task_alert_codes`/`run_alert_codes`/`pending_reconfirm`/`hardware_verified`/`ai_used` 列）均按以下契约显式呈现异常与限制：

| 告警码 | 级别 | 触发条件 | 人工可观察提示内容 |
| --- | --- | --- | --- |
| `TASK_ERROR` / `RUN_ERROR` | `error` | 任务或运行处于 `failed` / `timeout` / `interrupted` 或存在异常 | 异常类型、异常信息、堆栈节选、发生时间，以及失败前最后有效结果时间 |
| `STALE_DATA` | `warning` | `is_stale=true` 或质量标记含 `stale` | 过期原因、最后有效样本时间与最后有效结果时间，明确禁止作为当前有效结论 |
| `AWAITING_RECONFIRM` | `warning` | 存在未确认的断连/会话/固件切换边界 | 触发原因、旧段会话与人工 `confirm-recovery` 恢复命令 |
| `DATA_DISCONTINUOUS_OR_MISSING` | `warning` | 存在缺口事件、跳过范围或缺失样本 | 缺口/跳过计数，未知缺失样本数保持为空（未知）不伪造 |
| `NO_VALID_RESULTS` | `warning` | 尚未产出任何有效窗口结果 | 明确提示无有效结果；CSV 仍输出含错误/过期与告警码列的诊断行 |
| `HARDWARE_UNVERIFIED` | `info` | 非真机验收记录 | 明确声明模拟与本地回环不等于真实 MCU 实机验收通过 |
