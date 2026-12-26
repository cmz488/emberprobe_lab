# EmberProbe Lab 人工无 AI 接管与结果导出手册

本文档配套 [SKILL.md](SKILL.md)，约定 AI Agent 退出后开发者**完全不使用 AI** 即可连接同一工程、查看持久化 Kernel 上下文、独立控制后台任务并导出可复核结果的操作契约。

## 1. Agent 退出后的标准接管步骤

### 1.1 查看工程后端、Kernel 与后台任务总览

```bash
emberlab status <workspace>
emberlab tasks list <workspace>
```

- `emberlab status` 显示后端 PID、持久化 Kernel 代次与状态，以及后台任务总数、运行中、已暂停、待确认、失败与过期计数。
- `emberlab tasks list` 对存在错误、过期或待确认恢复的任务直接标注 `【错误】`、`【过期】`、`【待人工确认】`。

### 1.2 连接同一持久化 Kernel 查看交互上下文

```bash
# 进入交互式终端（退出不停止后端与后台任务）
emberlab connect <workspace>

# 或单次查看 Agent 留下的上下文变量
emberlab connect <workspace> -c "print(sorted(k for k in globals() if not k.startswith('_')))"
```

- 中断失控前台计算：`emberlab interrupt <workspace>`（保留交互变量与独立后台任务）。
- 重置持久化 Kernel：`emberlab restart <workspace>`（清空交互变量，保留工程后端与独立后台任务）。

### 1.3 独立控制后台任务与编辑新版本脚本

```bash
# 查看单个任务完整状态、代码快照 SHA-256、质量、过期与错误详情
emberlab tasks show <workspace> --task-id <task_id>

# 查看窗口分析结果历史
emberlab tasks results <workspace> --task-id <task_id> --limit 20

# 仅暂停/恢复/停止指定任务（不影响工程内其他并行任务）
emberlab tasks pause <workspace> --task-id <task_id> --reason "人工检查中间波形"
emberlab tasks resume <workspace> --task-id <task_id>
emberlab tasks stop <workspace> --task-id <task_id> --reason "采样观察完毕"

# 编辑原脚本后提交新任务（旧任务继续保留旧代码快照，绝不被改写）
emberlab tasks submit <workspace> -s emberlab/scripts/rolling_monitor.py --mode rolling --channels motor.speed
```

### 1.4 断连、会话切换或固件变更后的人工确认恢复

当任务因断连、会话切换、固件变更或历史清空进入 `awaiting_reconfirm` 时，直接 `resume` 会被系统拒绝（`RECOVERY_CONFIRMATION_REQUIRED`）。人工核对 `tasks show` 中的 `pending_confirmation` 后显式确认开启独立新分段：

```bash
emberlab tasks confirm-recovery <workspace> \
  --task-id <task_id> \
  --by <确认人姓名> \
  --expected-session <新会话ID> \
  --expected-firmware <新固件版本> \
  --note "已核对新会话边界，开启独立分段"
```

确认后旧分段封闭、开启独立新分段（`silent_stitching_occurred=false`），旧段与新段结果互不拼接。

## 2. 无需 AI 导出结果（在线与离线通用）

即使工程后端已经停止（`emberlab stop <workspace>`），人工仍可脱离 AI 与实时设备直接导出持久化任务或固化运行记录（严格只读、绝不自动执行脚本，导出元数据固定声明 `ai_used=false`）：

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

所有导出格式（JSON `alerts[]`、Markdown 顶部告警区块、CSV 状态/告警列）均按以下契约显式呈现异常与限制：

| 告警码 | 级别 | 触发条件 | 人工可观察提示内容 |
| --- | --- | --- | --- |
| `TASK_ERROR` / `RUN_ERROR` | `error` | 任务或运行处于 `failed` / `timeout` / `interrupted` 或存在异常 | 异常类型、异常信息、堆栈节选、发生时间，以及失败前最后有效结果时间 |
| `STALE_DATA` | `warning` | `is_stale=true` 或质量标记含 `stale` | 过期原因、最后有效样本时间与最后有效结果时间，明确禁止作为当前有效结论 |
| `AWAITING_RECONFIRM` | `warning` | 存在未确认的断连/会话/固件切换边界 | 触发原因、旧段会话与人工 `confirm-recovery` 恢复命令 |
| `DATA_DISCONTINUOUS_OR_MISSING` | `warning` | 存在缺口事件、跳过范围或缺失样本 | 缺口/跳过计数，未知缺失样本数保持为空（未知）不伪造 |
| `NO_VALID_RESULTS` | `warning` | 尚未产出任何有效窗口结果 | 明确提示无有效结果；CSV 仍输出含错误/过期列的诊断行 |
| `HARDWARE_UNVERIFIED` | `info` | 非真机验收记录 | 明确声明模拟与本地回环不等于真实 MCU 实机验收通过 |
