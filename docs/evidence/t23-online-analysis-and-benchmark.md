# v0.1 T23 在线分析时间线、故障隔离与三态性能对照验证证据

对应 Issue `#24`（验收关联 `A3`、`A5`；**本任务 PR 仅使用 `Refs #24`，不关闭 Issue**）。

> **真机验收状态与边界声明**：当前环境无真实 MCU、普通传感器与实机 VS Code EmberProbe 扩展，本记录全程在 `/tmp` 隔离测试工程中使用只读上游 T11+T19 叠加开发副本与合成采样输入执行无硬件回环验证：`hardware_executed = false`、`hardware_verified = false`、`a3_hardware_status = "unverified"`、`a5_hardware_status = "unverified"`、`real_credentials_used = false`、`permissions_modified = false`、`isolated_temp_projects_only = true`、`thresholds_enforced = false`。**模拟与本地回环绝不等于真机实测，A3/A5 实机签收与实测性能验收阈值须待真实台架基准实测后另行完成。**

## 1. 实现清单与复用接口（T16 / T17 / T18 / T19 / T20）

| 交付项 | 路径与说明 |
| --- | --- |
| 只读实测资料核对模块 | [src/emberlab/online_verification.py](../../src/emberlab/online_verification.py)（严格 fail-closed 解析与交叉核对：T19 工具白名单、阶段时间与真实窗口 ID 交叉校验、三态必填指标与一致性检查、时钟域声明一致性、新旧分段与结果数校验、防伪造实机与拒收自定阈值） |
| 只读核对 CLI 子命令 | [src/emberlab/_cli_online.py](../../src/emberlab/_cli_online.py) / `emberlab verify-online <bundle> [--json] [--output] [--markdown] [--require-hardware]`（[src/emberlab/cli.py](../../src/emberlab/cli.py)） |
| 上游 T11+T19 开发副本只读宿主 | [scripts/upstream_t23_online_harness.cjs](../../scripts/upstream_t23_online_harness.cjs)（只读加载开发副本真实 `AgentBridge`、`AgentService`、`createAgentRoutes`、`AgentOperations`、`LiveWatchController`、`SamplingArchive`、`LabStreamService`、`LabComputeService`、`src/agent/client.js` 与 `src/mcp/tools.js`，支持真实传输断连/重连与未读积压统计） |
| 端到端验证与三态基准脚本 | [scripts/verify_online_analysis_t23.py](../../scripts/verify_online_analysis_t23.py)（支持 `--dev-dir` 上游开发副本与无外置依赖的纯 Python 本地 127.0.0.1 回环双模式，独立 MCP 客户端子进程退出/重连） |
| 自动化测试套件 | [tests/test_online_verification.py](../../tests/test_online_verification.py)（38 项测试：真机资料包正例、回环 `unverified` 门禁、8 项解析 fail-closed 变异 + 25 项语义 fail-closed 变异、跨平台纯 Python 回环集成、证据一致性与可选上游开发副本集成） |
| 操作与只读资料包规范 | [docs/design/online-analysis-verification.md](../design/online-analysis-verification.md) |
| 脱敏结构化回环证据 | [docs/evidence/t23-online-benchmark-loopback.json](./t23-online-benchmark-loopback.json) |

### 上游基线与开发副本差异记录

- **上游基线**：`BakeSheep/EmberProbe-MCU-Flash-Debug` @ `48c61bceabec9080f1e44303199e3cc0ba06beb1`（14 文件 SHA-256 指纹已核验，确认不含拟议 `lab.*` 路由）。
- **叠加开发构建**：`v0.9.7 beta` + `upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch` + `upstream/emberprobe-48c61bce-t19/0002-t19-mcp-lab-compute-forwarding.patch`。
- **与正式版差异**：上游基线 `48c61bce` 与正式版均未包含 T11 实时流路由及 T19 MCP 计算转发工具。

## 2. A3 端到端在线分析时间线核对（上游开发副本回环）

通过真实上游 MCP（`variables_list`、`sampling_status`、`lab_status`、`lab_execute`、`lab_results`、`lab_interrupt`）、T20 `inspect_workspace_variables` / `export_task_results` 与 T16/T18 `submit_background_task`（订阅显示通道 `motor_speed` 与非图表隐藏通道 `motor_current`），并按当前宿主时钟纪元（`1798278847419.0 ms` = `2026-12-26T09:54:07.419Z`）驱动单次连续采样：

| 阶段 / 观察项 | 宿主观察时刻（UTC） | 窗口产出时刻（UTC） | 窗口标识 / 序号 | 样本时间区间（`host_monotonic_aligned`, ms） | 质量标记 | 采样活动 |
| --- | --- | --- | --- | --- | --- | --- |
| 采样启动 | `2026-12-26T09:54:07.419Z` | — | — | 起点 `1798278847419.0` | — | `true` |
| 更新 #1（初始在线） | `2026-12-26T09:54:12.243Z` | `09:54:11.412Z` | `win-e8528d31f9d2` / `#1` | `[1798278847424.0, 1798278847424.0]` | `["valid"]` | `true` |
| 更新 #2（采样结束前第 2 窗） | `2026-12-26T09:54:13.761Z` | `09:54:12.934Z` | `win-672f57ebc179` / `#2` | `[1798278847424.0, 1798278847429.0]` | `["valid"]` | `true` |
| 更新 #3（前台忙 `09:54:14.459Z..16.793Z`） | `2026-12-26T09:54:17.641Z` | `09:54:15.908Z`（严格落于忙区间内） | `win-b774aeb9c747` / `#3` | `[1798278847424.0, 1798278847434.0]` | `["valid"]` | `true` |
| 更新 #4（面板关闭 `panel_count=0`，独立 MCP 客户端进程 #1 `pid=3253923` 观察并退出） | `2026-12-26T09:54:19.984Z` | `09:54:18.357Z` | `win-46d3108ffb7a` / `#4` | `[1798278847429.0, 1798278847439.0]` | `["valid"]` | `true` |
| 更新 #5（进程 #1 退出后 `09:54:19.984Z..19.999Z` 零客户端期间产窗，独立 MCP 客户端进程 #2 `pid=3254043` 重连观察 + 人工无 AI 接管导出） | `2026-12-26T09:54:21.536Z` | `09:54:19.986Z`（严格落于零客户端退出窗口内） | `win-2e9b47efe350` / `#5` | `[1798278847434.0, 1798278847444.0]` | `["valid"]` | `true` |
| 采样结束 | `2026-12-26T09:54:22.339Z` | — | — | — | — | `false` |

- 采样结束前经 MCP 观察到 **5 次不同窗口更新**；对话退出验证使用**两个不同 OS 进程的独立 MCP 客户端**（`mcp-dialog-session-1` `pid=3253923` 退出确认死亡 -> 零客户端期间产窗 #5 -> `mcp-dialog-session-2` `pid=3254043` 重连确认），人工无 AI CLI `emberlab connect` 成功读取 Kernel 交互变量，T20 离线导出 `ai_used = false`。注：该验证覆盖独立 MCP 客户端进程退出与重连边界，外部真实宿主（VS Code + 外部 Coding Agent UI 会话关闭）仍留待实机联调。

## 3. A5 故障注入与上游采样隔离核对

| 故障场景 | 注入方式与接口路径 | 关键核验结果 | 上游阻塞 | 故障期间/退出后上游样本数 |
| --- | --- | --- | --- | ---: |
| `backlog_gap` | `set_max_batches=4` + `handleSampleGap("backlog_dropped")` + T17/T16 `latest` | 检出 1 条缺口事件与 1 条跳过范围，`missing_sample_count = null`（显式存在、未知不伪造） | `false` | 20 |
| `disconnect_recovery` | **双路径实测**：<br>1. **真实传输断开**：停掉 `AgentBridge` HTTP 监听触发真实 `BRIDGE_UNAVAILABLE` -> 重启监听重连；<br>2. **固件/会话切换**：`change_elf` 触发 `SESSION_CHANGED`（`sess-live-4` / `555555555555`） | 传输断开进入 `awaiting_reconfirm`（`pause_reason = "transport_disconnected"`、`stale = true`），拒绝未确认 `resume`，确认后开启独立 `seg-002` 并产出结果；随后固件切换再次 `awaiting_reconfirm` 并拒绝盲恢复，确认后开启独立 `seg-003`（`previous_segment = "seg-001"`、`new_segment_result_count = 1`、`silent_stitching_occurred = false`） | `false` | 16 |
| `task_exception` | 并发提交故障累积任务在第 2 窗抛 `ZeroDivisionError` 与健康兄弟滚动任务 | 故障任务转 `failed`（定位 `ZeroDivisionError`、保留 `last_valid_sample_time` 并标 `stale`）；兄弟任务持续推进至第 3 窗 | `false` | 8 |
| `lab_exit` | 经 MCP `lab_stop` 优雅停止工程 A + 强杀工程 B 后端进程 + T18 双工程跨任务查验 | 优雅停止释放订阅（`graceful_stop_unsubscribed = 1`），优雅与强杀后孤儿工作进程均为 `0`，`sampling_stopped_by_lab = false`；跨工程查任务返回 `TASK_NOT_FOUND` | `false` | 16 |

## 4. 三态性能对照与时钟来源说明（不自定实测验收阈值）

三态均在**完全一致**的固件（`t23_bench_synthetic.elf@555555555555`）、4 通道集合（`motor_speed`、`hidden_curve_var`、`motor_current`、`fault_flag`）、配置目标间隔（`5.0 ms` / `200 Hz` 仅作参考，不替代有效吞吐）与每态 `80` 帧（`320` 样本）合成突发下实测记录；**`thresholds_enforced = false`、`threshold_policy = "deferred_until_real_hardware_baseline"`**。

| 负载状态 | 上游有效吞吐 (samples/s) | Lab 有效吞吐 (samples/s) | 分析窗口数 | 缺口 / 未读积压最大深度 / 淘汰 | 上游 RSS 峰值 (MB) | Lab 总 RSS 峰值 (MB) | 上游 CPU (s / %) | Lab 总 CPU (s / %) | 上游阻塞 |
| --- | ---: | ---: | ---: | --- | ---: | ---: | --- | --- | --- |
| `lab_disabled` | 785.07 | 0 | 0 | 0 / 0 / 0 | 88.32 | 0 | 0.0136 / 3.35% | 0 / 0% | `false` |
| `subscribe_only` | 769.53 | 769.53 | 0 | 0 / 1 / 0 | 88.51 | 164.59 | 0.0402 / 9.67% | 0.05 / 12.02% | `false` |
| `analysis_running` | 780.14 | 780.14 | 40 | 0 / 7 / 0 | 88.66 | 469.96（后端+Kernel 327.15 + Worker 142.81） | 0.0249 / 6.07% | 0.17 / 41.44% | `false` |

### 分段延迟与时钟来源明细

| 负载状态 | 分段名称 | 时钟来源 | 时钟角色 | 跨时钟 / 已校准 | 样本数 | p50 (ms) | p95 (ms) | max (ms) |
| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| `lab_disabled` | `upstream_frame_delivery_ms` | `host_monotonic_hrtime` | `host_monotonic` | `false / true` | 80 | 0.0351 | 0.1277 | 0.3114 |
| `subscribe_only` | `upstream_frame_delivery_ms` | `host_monotonic_hrtime` | `host_monotonic` | `false / true` | 80 | 0.0679 | 0.2408 | 0.3370 |
| `subscribe_only` | `lab_pull_roundtrip_ms` | `host_perf_counter` | `host_monotonic` | `false / true` | 80 | 5.0411 | 6.1101 | 6.9638 |
| `analysis_running` | `upstream_frame_delivery_ms` | `host_monotonic_hrtime` | `host_monotonic` | `false / true` | 80 | 0.0616 | 0.1184 | 0.3365 |
| `analysis_running` | `window_eval_compute_ms` | `host_perf_counter` | `host_monotonic` | `false / true` | 40 | 0.0370 | 0.0474 | 0.0609 |
| 全部三态 | `device_sampling_to_host_result_uncalibrated` | `device_vs_host_uncalibrated` | `cross_clock_uncalibrated` | `true / false` | 0 | `null` | `null` | `null` |

## 5. 只读资料核对器与负例对照

- `emberlab verify-online` 对本次回环资料包返回软件核对退出码 `0`，启用 `--require-hardware` 门禁返回退出码 `1`（拒绝将回环标为真机通过）。
- 验证脚本内建 7 组受控负例全部 `7/7` 精准拒收；单元测试额外覆盖 8 项解析级 fail-closed 变异与 25 项语义级 fail-closed 变异（含删时钟布尔、空时钟来源、空 `clock_domains`、缺失三态必填指标、吞吐/RSS 不一致、阶段时间 2020/2030 造假、伪造窗口 ID、非法 `lab_bogus` 工具名、同分段 `seg-001` 伪恢复等），全部拒收并给出明确诊断。

## 6. 本地验证与跨平台 CI 记录

- **代码风格与扁平度**：`uv run --locked ruff check .`（0 错误）；新增与修改文件 AST 控制流嵌套深度全部 `<= 2`；`node --check scripts/upstream_t23_online_harness.cjs` 通过。
- **安装冒烟**：`uv run --locked python scripts/smoke_install_and_doctor.py --output /tmp/t23-smoke.json` 通过（exit 0）。
- **T23 专项测试（本轮含本地隔离开发副本）**：`EMBERPROBE_UPSTREAM_T19_DEV_DIR=/tmp/ep-dev-t11-t19 EMBERPROBE_UPSTREAM_T19_BASE_DIR=/tmp/ep-base-48c61bce uv run --locked pytest -v tests/test_online_verification.py` -> `38 passed`。
- **关联回归（本轮实跑）**：`uv run --locked pytest -q tests/test_cli.py tests/test_raw_verification.py tests/test_stream_resilience.py` -> `61 passed, 2 skipped`（2 项 skipped 为未设置 `EMBERPROBE_UPSTREAM_DEV_DIR` 时的既有上游外部路径测试）。
- **全仓本地回归（首轮 `5426db1` 实跑基线）**：设置 `EMBERPROBE_UPSTREAM_T19_DEV_DIR` 与 `EMBERPROBE_UPSTREAM_T19_BASE_DIR` 时全量 `pytest` 为 `387 passed, 4 skipped`（4 项 skipped 均为未设 `EMBERPROBE_UPSTREAM_DEV_DIR` 的既有 T11/T13 外部路径测试，未放宽或删除任何用例）；本轮新增 22 项 T23 单元测试后的全仓双平台回归由推送触发的 GitHub Actions CI 完整执行。
- **GitHub Actions 双平台 CI（PR #48 首轮 `5426db1`）**：
  - `push`：[Run 51928209794](https://github.com/cmz488/emberprobe_lab/actions/runs/51928209794)（`ubuntu-latest` + `windows-latest` 全绿）
  - `pull_request`：[Run 51928235011](https://github.com/cmz488/emberprobe_lab/actions/runs/51928235011)（`ubuntu-latest` + `windows-latest` 全绿）
  - 本轮修复推送后将触发新一轮 `ubuntu-latest` + `windows-latest` 全量 CI，结果可在 PR #48 Checks 页复核。

## 7. 明确列出的未验证证据（Issue #24 保持 Open）

1. **A3 实机在线计算（未验证）**：真实 MCU + 普通传感器持续采样下，经真实 VS Code 宿主与外部 Coding Agent UI 会话在采样结束前观察至少两个不同窗口更新，并验证前台忙、真实关闭 Live Watch 面板与真实退出外部 AI 对话后任务持续推进。
2. **A5 实机断连与故障隔离（未验证）**：真实探针/MCU 物理断连重连、重新刷写真实固件 ELF、慢消费者真实积压、任务异常与 Lab 退出时核对真实探针采样及波形显示零阻塞。
3. **真实硬件台架三态性能基线与验收门槛（未验证）**：真实硬件下 `lab_disabled` / `subscribe_only` / `analysis_running` 的吞吐、延迟、内存与 CPU 基准尚未实测，正式性能验收阈值待实机基线完成后确定。
4. **Windows 真实桌面宿主实机联调（未验证）**：Windows 自动化验证以 GitHub Actions `windows-latest` CI 为准，Windows 实机联调另验。

## 8. 复现命令

```bash
uv run --locked ruff check .
EMBERPROBE_UPSTREAM_T19_DEV_DIR=/tmp/ep-dev-t11-t19 \
EMBERPROBE_UPSTREAM_T19_BASE_DIR=/tmp/ep-base-48c61bce \
  uv run --locked pytest -v tests/test_online_verification.py
uv run --locked python scripts/verify_online_analysis_t23.py \
  --dev-dir /tmp/ep-dev-t11-t19 \
  --base-dir /tmp/ep-base-48c61bce \
  --burst-frames 80 --interval-ms 5.0 \
  --output docs/evidence/t23-online-benchmark-loopback.json
```
