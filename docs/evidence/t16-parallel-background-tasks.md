# v0.1 T16 管理并行后台任务验证记录

对应 Issue `#17`（验收关联 `A3`、`A4`；**由于 `A3` 实机联调后续另验，本票 PR 使用 `Refs #17`，不关闭 Issue**）。

> **范围与真机声明**：本票全部软件验证均在 `/tmp` 隔离测试工程内使用多进程真实工程后端与本地 `127.0.0.1` 可控回环数据源 / 录制样本完成：`hardware_executed = false`、`hardware_verified = false`、`a3_hardware_status = "unverified"`、`real_credentials_used = false`、`isolated_temp_projects_only = true`。未操作真实 MCU 设备、未使用真实凭据、未修改其他工程或现有用户服务。**模拟与回环绝不等于实测，`A3` 实机联调后续另验。**

## 1. 统一架构与模块入口（复用 T18，接入 T17，保留 T15）

本票未引入第二套独立任务系统，所有新能力均直接构建在已合并的 T18 工程级隔离任务体系之上：

- **统一任务路由与命名空间**（[src/emberlab/_backend_server.py](../../src/emberlab/_backend_server.py)、[src/emberlab/kernel_backend.py](../../src/emberlab/kernel_backend.py)）：
  - 复用同一 `_IsolatedTaskManager`、同一 `task_id` 命名空间（`task-<12hex>`）、同一 `self._tasks` 内存表、同一并发配额 `policy.limits.max_concurrent_tasks`（同时约束 T18 通用任务与 T16 三模式任务）、同一 `audit.jsonl` 脱敏审计与三重请求头鉴权；
  - 复用 `POST /v1/tasks`（含 `mode` 时创建快照/滚动/累积隔离分析任务；省略 `mode` 时保持原 T18 行为）、`GET /v1/tasks`、`GET /v1/tasks/<task_id>`、`GET /v1/tasks/<task_id>/results` 与 `POST /v1/tasks/<task_id>/control`（`pause`/`resume`/`stop`/`confirm_recovery`）。
- **T18 进程隔离与守卫不降级**（[src/emberlab/_task_worker.py](../../src/emberlab/_task_worker.py)、[src/emberlab/_stream_task_runner.py](../../src/emberlab/_stream_task_runner.py)）：
  - 每个快照/滚动/累积任务均运行在专属隔离工作子进程（`emberlab._task_worker --mode stream_eval`）中，享有 T18 全套边界：脱敏环境变量、系统资源限额（Linux `RLIMIT_AS`/`RLIMIT_CPU`、Windows Job Object）、PEP 578 `sys.addaudithook` 路径/进程派生/信号/高危 `ctypes` 守卫、输出与异常脱敏截断及防孤儿退出保护（通过常驻进程级 spawner 线程派生子进程，消除 Linux `PR_SET_PDEATHSIG` 临时 HTTP 线程退出误杀问题）；
  - 协议通道通过 `os.dup(1)` 迁移至私有 fd 并将 fd 1 重定向至 `devnull` 且带 `EMBERLAB_PROTO_V1:` 帧头，物理隔离脚本 `sys.__stdout__`/`os.write(1)` 噪声；协议异常统一包装为结构化 `WorkerProtocolError` 并记录 `task_failed`；
  - `start_time`/`end_time` 明确限定仅支持 `recording` 录制源的 `snapshot` 模式（`batch_interval_s` 仅支持 `recording`），对 `bridge_live` 显式校验拒绝，禁止接受后静默忽略；
  - 并发配额通过锁内原子预留槽位与 `_starting_tasks` 登记防止多线程 TOCTOU 超配额并确保 `shutdown_all` 覆盖启动中任务；对 T17 协调器全部访问经 `_pull_lock` 严格串行化；在途求值期间 `pause` 冻结提交（不覆写 `snapshot` 为 `completed`），`stop` 立即丢弃在途结果与强杀退出码而不伪造故障诊断；
  - Bridge 凭据仅留存在受信任后端数据拉取侧，绝不进入用户脚本子进程环境。
- **T15 快照固化与离线只读查验**（[src/emberlab/background_tasks.py](../../src/emberlab/background_tasks.py)）：
  - 任务提交时在受控 `runs_dir/tasks/<task_id>/snapshot/` 原子固化 `code.py`（附 SHA-256）、`config.json`、`lab.toml` 与 `channels.toml`；
  - 运行期始终执行固化副本，编辑源脚本或工程配置不影响正在运行及历史任务；后端停机后仍可通过离线只读 API/CLI 查验任务详情、窗口结果、事件与固化源码（绝不自动执行代码）。
- **T17 真实协调器接入**（[src/emberlab/_stream_task_runner.py](../../src/emberlab/_stream_task_runner.py)）：
  - 实时任务直接调用 `open_live_stream` 与 `LiveStreamTaskCoordinator`（`StreamPolicyConfig`），完整承接 `latest`/`complete`/`stop` + `batch_size` 缺失策略、长轮询超时 `stale` 标记（不伪造缺失样本数）及断连/会话/固件切换 `awaiting_reconfirm` 与显式 `confirm_recovery` 分段恢复（新分段开启时 `cumulative` 自动重置分段累计范围与子进程状态，严禁静默拼接）。
- **CLI 与测试/验证脚本**：
  - 扩展统一 `emberlab tasks` 子命令（[src/emberlab/cli.py](../../src/emberlab/cli.py)）；
  - 自动化多进程集成测试：[tests/test_background_tasks.py](../../tests/test_background_tasks.py)（10 项多进程端到端与复核回归场景）；
  - 独立可复核验证脚本：[scripts/verify_background_tasks_t16.py](../../scripts/verify_background_tasks_t16.py) 与脱敏结构化证据 [docs/evidence/t16-parallel-tasks-verification.json](./t16-parallel-tasks-verification.json)。

## 2. 验收项实测覆盖摘要（软件多进程 + 可控回环数据源）

| 验收维度 | 覆盖场景与真实多进程验证点 | 实测结果（脱敏） |
| --- | --- | --- |
| 三模式并发与输入范围 | 同一本地回环 Bridge 并发运行 `snapshot`、`rolling(window_size=3)`、`cumulative` 并与顺序执行逐项比对；全参数/越界/符号链接/跨工程反例提交前拒收 | 通过：`snapshot` 固定 `[1.0, 3.0]` 且完成后不随新批改变；`rolling` 推进 `[1.0, 3.0] -> [2.0, 4.0] -> [4.0, 6.0]`；`cumulative` 保持起点 `1.0` 推进至 `6.0` 且累计状态隔离；并发与顺序输出一致；非法提交零残留 |
| 独立暂停/恢复/停止与防重启 | 三任务并行仅暂停 A、恢复 A 从精确游标续读、停止 B 释放独立订阅（`sampling_stopped=false`）；终态再次 `pause`/`resume`/`stop`/`confirm_recovery` 拒绝；暂停态直接停止与多线程并发控制竞争 | 通过：暂停期间仅目标冻结；恢复无丢批无重批；已停止任务返回 `409 TASK_TERMINAL` 不自动重启且状态/结果不变；并发竞争收敛为单一 `stopped` 终态无孤儿 |
| 前台忙、终端退出与 Kernel 重置 | 持久 Kernel 执行长耗时计算持有前台锁期间后台持续更新且控制不阻塞；中断前台、退出独立 CLI 进程、重置 Kernel（代次 `1 -> 2`、清空命名空间）后后台任务持续推进；停机清理零孤儿并支持离线只读查验 | 通过：前台忙与重置期间 `rolling`/`cumulative` 持续更新、累计状态完整保留；停机后工作子进程 PID 全部退出且订阅全部释放，离线可读历史结果与快照 |
| 故障任务诊断、守卫与脱敏 | 并发注入 `ZeroDivisionError`、返回 `NaN` / 非 `Mapping`、跨工程文件读取触发 T18 守卫与超长含令牌报错 | 通过：仅故障任务进入 `failed`，保留最后有效结果与 `last_valid_sample_time`/`last_valid_result_at` 并标 `stale`，健康兄弟任务继续运行；错误/回溯脱敏截断，`audit.jsonl` 记录 `RUNTIME_GUARD_REJECTED` |
| T17 缺失策略与跨会话分段恢复 | 缺口 `seq=11` + `batch_size=2` 下对照 `latest`/`complete`（补读成功与历史缺失失败）/`stop`；注入超时验证 `stale`；切换会话与固件（`sess-A/fw@1.0 -> sess-B/fw@2.0`）核验 `awaiting_reconfirm`、错误核对拒收、已停止兄弟不复活及 `confirm_recovery` 独立分段 | 通过：完整由 `LiveStreamTaskCoordinator` 驱动；确认恢复开启 `seg-002`（`silent_stitching_occurred=false`），两段独立追溯 |
| T15 快照与 T18 双工程隔离 | 提交后修改源脚本与 `channels.toml`；`max_concurrent_tasks` 同时管束 T18 与 T16；双工程并行运行并验证跨工程查询/取结果/控制被拒与单边重启/停机不串扰 | 通过：旧任务按固化快照执行且哈希不变；超配额返回 `RESOURCE_LIMIT_EXCEEDED`；跨工程返回 `404 TASK_NOT_FOUND` 并记录脱敏审计 |

## 3. 供 T20 对接的最小使用示例

以下示例覆盖 T20 Skill 接管与导出所需的全部核心操作（提交三模式 → 列表/查询 → 取结果 → 暂停/恢复/确认恢复/停止），统一复用 `task_id` 与 `/v1/tasks` 生命周期：

### Python API 示例

```python
from pathlib import Path
import emberlab

ws = Path("/path/to/authorized_project")
emberlab.start_backend(ws)

# 1. 提交三种模式任务（支持 bridge_live 传 channels，或 recording 传 input_path）
snap = emberlab.submit_background_task(
    ws,
    "emberlab/scripts/analyze_window.py",
    mode="snapshot",
    name="temp_snapshot",
    channels=["sensor.temp"],
)
roll = emberlab.submit_background_task(
    ws,
    "emberlab/scripts/analyze_window.py",
    mode="rolling",
    name="temp_rolling",
    channels=["sensor.temp"],
    gap_policy="latest",
    batch_size=1,
    window_size=10,
    stale_after_s=5.0,
)
cum = emberlab.submit_background_task(
    ws,
    "emberlab/scripts/analyze_window.py",
    mode="cumulative",
    name="temp_cumulative",
    channels=["sensor.temp"],
    gap_policy="complete",
)

# 2. 列表、详情与结果查询（后端停机后同一函数自动切换离线只读加载）
summaries = emberlab.list_background_tasks(ws)
detail = emberlab.get_background_task(ws, roll.task_id)
results = emberlab.get_background_task_results(ws, roll.task_id, limit=20)
frozen_code = detail.read_code_snapshot()  # 只读固化源码快照

# 3. 独立暂停、恢复、跨会话分段确认恢复与停止
emberlab.pause_background_task(ws, roll.task_id, reason="人工核查当前窗口", actor="human")
emberlab.resume_background_task(ws, roll.task_id, actor="human")
# 若因断连或会话/固件变更进入 awaiting_reconfirm：
# emberlab.confirm_background_task_recovery(
#     ws,
#     cum.task_id,
#     confirmed_by="human",
#     expected_session_id="sess-new",
#     expected_firmware="fw@2.0",
#     note="已核对固件变更",
# )
emberlab.stop_background_task(ws, roll.task_id, reason="完成观察", actor="human")
```

### CLI 示例

```bash
# 提交滚动分析任务（录制源或实时源）
emberlab tasks . --submit-script emberlab/scripts/analyze_window.py \
  --mode rolling --channels sensor.temp --gap-policy latest --window-size 10 --auto-start --json

# 列出工程全部后台任务（含错误/过期/待确认状态，离线可读）
emberlab tasks . --json

# 查询单任务详情与窗口结果列表
emberlab tasks . --task-id <task_id> --action get --json
emberlab tasks . --task-id <task_id> --action results --limit 20 --json

# 独立暂停、恢复、跨会话确认恢复与停止
emberlab tasks . --task-id <task_id> --action pause --reason "人工核查" --json
emberlab tasks . --task-id <task_id> --action resume --json
emberlab tasks . --task-id <task_id> --action confirm-recovery \
  --confirmed-by human --expected-session-id sess-new --expected-firmware fw@2.0 --json
emberlab tasks . --task-id <task_id> --action stop --reason "结束任务" --json
```

## 4. 明确列出的未验证证据（模拟不等于实测）

1. **A3 实机联调（未验证）**：真实 MCU + 普通传感器持续采样条件下，通过真实 VS Code + 兼容 EmberProbe MCP 提交滚动脚本并在采样结束前连续观察多个窗口更新（含真实关闭图表、退出对话、前台忙与重连记录），留待后续实机验收环节单独补证。
2. **Windows 平台真实宿主与实机验证（未验证）**：本轮本地验证在 Linux 环境完成；Windows 自动化验证以 GitHub Actions `windows-latest` CI 为准，Windows 实机联调另验。
3. **真实 EmberProbe 生产构建下的多通道性能基准（未验证）**：关闭 Lab、仅订阅、并行运行多后台任务三种状态的真机吞吐/延迟/CPU/内存对照留待 T23/T24 实测收敛。

## 5. 本地验证结果与复现命令

- `uv run --locked ruff check .`：通过（0 错误）
- 全部新增与修改文件 AST 控制流嵌套深度核查：全部函数 `<= 2` 层
- `uv run --locked pytest -v tests/test_background_tasks.py`：`10 passed`（含并发配额原子性、T18 统一客户端与 CLI `--reason` 兼容、三类模式在途暂停冻结与在途停止无迟到结果/无伪造故障、`bridge_live` 拒收 `start_time`/`end_time`/`batch_interval_s` 及私有协议 fd 隔离与 `WorkerProtocolError` 包装回归）
- `uv run --locked pytest -q`（全量离线与本地回环回归，含 T13/T14/T15/T16/T17/T18/T19）：`351 passed, 5 skipped`（5 项 skipped 为原有依赖上游外部开发副本环境变量的既有跳过项，未放宽或删除任何测试）
- `uv run --locked python scripts/verify_background_tasks_t16.py --output docs/evidence/t16-parallel-tasks-verification.json`：通过（`software_verification_passed = true`、`hardware_executed = false`、`a3_hardware_status = "unverified"`）

```bash
uv run --locked ruff check .
uv run --locked pytest -v tests/test_background_tasks.py
uv run --locked pytest -q
uv run --locked python scripts/verify_background_tasks_t16.py --output /tmp/t16-verify.json
```
