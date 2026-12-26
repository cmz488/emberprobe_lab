# v0.1 T23 在线分析时间线、故障隔离与三态性能对照验证证据

对应 Issue `#24`（验收关联 `A3`、`A5`；**本任务 PR 仅使用 `Refs #24`，不关闭 Issue**）。

> **真机验收状态与边界声明**：当前环境无真实 MCU、普通传感器与实机 VS Code EmberProbe 扩展，本记录全程在 `/tmp` 隔离测试工程中使用只读上游 T11+T19 叠加开发副本与合成采样输入执行无硬件回环验证：`hardware_executed = false`、`hardware_verified = false`、`a3_hardware_status = "unverified"`、`a5_hardware_status = "unverified"`、`real_credentials_used = false`、`permissions_modified = false`、`isolated_temp_projects_only = true`、`thresholds_enforced = false`。**模拟与本地回环绝不等于真机实测，A3/A5 实机签收与实测性能验收阈值须待真实台架基准实测后另行完成。**

## 1. 实现清单与复用接口（T16 / T17 / T18 / T19 / T20）

| 交付项 | 路径与说明 |
| --- | --- |
| 只读实测资料核对模块 | [src/emberlab/online_verification.py](../../src/emberlab/online_verification.py)（公开导出 `verify_a3_online_timeline`、`verify_a5_fault_isolation`、`verify_three_state_benchmark`、`verify_online_acceptance`、`load_online_verification_bundle`、`verify_online_bundle`、`render_online_verification_markdown` 等） |
| 只读核对 CLI 子命令 | [src/emberlab/_cli_online.py](../../src/emberlab/_cli_online.py) / `emberlab verify-online <bundle> [--json] [--output] [--markdown] [--require-hardware]`（[src/emberlab/cli.py](../../src/emberlab/cli.py)） |
| 上游 T11+T19 开发副本只读宿主 | [scripts/upstream_t23_online_harness.cjs](../../scripts/upstream_t23_online_harness.cjs)（只读加载开发副本真实 `AgentBridge`、`AgentService`、`createAgentRoutes`、`AgentOperations`、`LiveWatchController`、`SamplingArchive`、`LabStreamService`、`LabComputeService`、`src/agent/client.js` 与 `src/mcp/tools.js`，不修改开发副本） |
| 端到端验证与三态基准脚本 | [scripts/verify_online_analysis_t23.py](../../scripts/verify_online_analysis_t23.py)（支持 `--dev-dir` 上游开发副本与无外置依赖的纯 Python 本地 127.0.0.1 回环双模式） |
| 自动化测试套件 | [tests/test_online_verification.py](../../tests/test_online_verification.py)（覆盖真机资料包正例、回环 `unverified` 门禁、11 项 fail-closed 负例、跨平台纯 Python 回环集成、证据一致性与可选上游开发副本集成） |
| 操作与只读资料包规范 | [docs/design/online-analysis-verification.md](../design/online-analysis-verification.md) |
| 脱敏结构化回环证据 | [docs/evidence/t23-online-benchmark-loopback.json](./t23-online-benchmark-loopback.json) |

### 上游基线与开发副本差异记录

- **上游基线**：`BakeSheep/EmberProbe-MCU-Flash-Debug` @ `48c61bceabec9080f1e44303199e3cc0ba06beb1`（14 文件 SHA-256 指纹已核验，确认不含拟议 `lab.*` 路由）。
- **叠加开发构建**：`v0.9.7 beta` + `upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch` + `upstream/emberprobe-48c61bce-t19/0002-t19-mcp-lab-compute-forwarding.patch`。
- **与正式版差异**：上游基线 `48c61bce` 与正式版均未包含 T11 实时流路由及 T19 MCP 计算转发工具。

## 2. A3 端到端在线分析时间线核对（上游开发副本回环）

通过真实上游 MCP（`variables_list`、`sampling_status`、`lab_status`、`lab_execute`、`lab_results`、`lab_interrupt`）、T20 `inspect_workspace_variables` / `export_task_results` 与 T16/T18 `submit_background_task`（订阅显示通道 `motor_speed` 与非图表隐藏通道 `motor_current`）执行单次连续采样窗口验证：

| 阶段 / 观察项 | 宿主观察时刻（UTC） | 窗口产出时刻（UTC） | 窗口标识 / 序号 | 样本时间区间（`host_monotonic_aligned`, ms） | 质量标记 | 采样活动 |
| --- | --- | --- | --- | --- | --- | --- |
| 采样启动 | `2026-12-26T09:07:35.245Z` | — | — | — | — | `true` |
| 更新 #1（初始在线） | `2026-12-26T09:07:40.887Z` | `09:07:39.950Z` | `win-20cfbe3586bd` / `#1` | `[1735200000005.0, 1735200000005.0]` | `["valid"]` | `true` |
| 更新 #2（采样结束前第 2 窗） | `2026-12-26T09:07:42.692Z` | `09:07:41.740Z` | `win-599afc90c1da` / `#2` | `[1735200000005.0, 1735200000010.0]` | `["valid"]` | `true` |
| 更新 #3（前台忙 `09:07:43.530Z..46.583Z`） | `2026-12-26T09:07:47.768Z` | `09:07:45.495Z`（严格落于忙区间内） | `win-915178766b95` / `#3` | `[1735200000005.0, 1735200000015.0]` | `["valid"]` | `true` |
| 更新 #4（面板关闭 `panel_count=0`） | `2026-12-26T09:07:50.085Z` | `09:07:48.818Z` | `win-9983d8ccf8b2` / `#4` | `[1735200000010.0, 1735200000020.0]` | `["valid"]` | `true` |
| 更新 #5（对话退出后重连与无 AI 导出） | `2026-12-26T09:07:52.502Z` | `09:07:51.136Z` | `win-30e4c3792678` / `#5` | `[1735200000015.0, 1735200000025.0]` | `["valid"]` | `true` |
| 采样结束 | `2026-12-26T09:07:54.809Z` | — | — | — | — | `false` |

- 采样结束前经 MCP 观察到 **5 次不同窗口更新**（远超 `>= 2` 要求），人工无 AI CLI `emberlab connect` 成功读取 Kernel 交互变量，T20 离线导出 `ai_used = false`。

## 3. A5 故障注入与上游采样隔离核对

| 故障场景 | 注入方式与接口路径 | 关键核验结果 | 上游阻塞 | 故障期间/退出后上游样本数 |
| --- | --- | --- | --- | ---: |
| `backlog_gap` | `set_max_batches=4` + `handleSampleGap("backlog_dropped")` + T17/T16 `latest` | 检出 1 条缺口事件与 1 条跳过范围，`missing_sample_count = null`（未知不伪造） | `false` | 20 |
| `disconnect_recovery` | `change_elf` 触发真实固件/会话切换（`sess-live-3` / `555555555555`） | 任务暂停入 `awaiting_reconfirm` 并标 `stale`，未确认 `resume` 遭 `RECOVERY_CONFIRMATION_REQUIRED` 拒绝；显式确认后开启独立 `seg-002`（`silent_stitching_occurred = false`） | `false` | 4 |
| `task_exception` | 并发提交故障累积任务在第 2 窗抛 `ZeroDivisionError` 与健康兄弟滚动任务 | 故障任务转 `failed`（定位 `ZeroDivisionError`、保留 `last_valid_sample_time` 并标 `stale`）；兄弟任务持续推进至第 3 窗 | `false` | 8 |
| `lab_exit` | 经 MCP `lab_stop` 优雅停止工程 A + 强杀工程 B 后端进程 + T18 双工程跨任务查验 | 优雅停止释放订阅（`graceful_stop_unsubscribed = 1`），优雅与强杀后孤儿工作进程均为 `0`，`sampling_stopped_by_lab = false`；跨工程查任务返回 `TASK_NOT_FOUND` | `false` | 16 |

## 4. 三态性能对照与时钟来源说明（不自定实测验收阈值）

三态均在**完全一致**的固件（`t23_bench_synthetic.elf@555555555555`）、4 通道集合（`motor_speed`、`hidden_curve_var`、`motor_current`、`fault_flag`）、配置目标间隔（`5.0 ms` / `200 Hz` 仅作参考，不替代有效吞吐）与每态 `80` 帧（`320` 样本）合成突发下实测记录；**`thresholds_enforced = false`、`threshold_policy = "deferred_until_real_hardware_baseline"`**。

| 负载状态 | 上游有效吞吐 (samples/s) | Lab 有效吞吐 (samples/s) | 分析窗口数 | 缺口 / 未读积压最大深度 / 淘汰 | 上游 RSS 峰值 (MB) | Lab 总 RSS 峰值 (MB) | 上游 CPU (s / %) | Lab 总 CPU (s / %) | 上游阻塞 |
| --- | ---: | ---: | ---: | --- | ---: | ---: | --- | --- | --- |
| `lab_disabled` | 760.85 | 0 | 0 | 0 / 0 / 0 | 87.63 | 0 | 0.0208 / 4.94% | 0 / 0% | `false` |
| `subscribe_only` | 741.80 | 741.80 | 0 | 0 / 1 / 0 | 87.66 | 162.77 | 0.0836 / 19.39% | 0.08 / 18.55% | `false` |
| `analysis_running` | 738.45 | 738.45 | 40 | 0 / 8 / 0 | 75.51 | 473.27（后端+Kernel 328.73 + Worker 144.55） | 0.0399 / 9.22% | 0.23 / 53.08% | `false` |

### 分段延迟与时钟来源明细

| 负载状态 | 分段名称 | 时钟来源 | 时钟角色 | 跨时钟 / 已校准 | 样本数 | p50 (ms) | p95 (ms) | max (ms) |
| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| `lab_disabled` | `upstream_frame_delivery_ms` | `host_monotonic_hrtime` | `host_monotonic` | `false / true` | 80 | 0.0877 | 0.1649 | 0.2059 |
| `subscribe_only` | `upstream_frame_delivery_ms` | `host_monotonic_hrtime` | `host_monotonic` | `false / true` | 80 | 0.1106 | 0.2144 | 0.3392 |
| `subscribe_only` | `lab_pull_roundtrip_ms` | `host_perf_counter` | `host_monotonic` | `false / true` | 80 | 5.2867 | 6.3007 | 15.5251 |
| `analysis_running` | `upstream_frame_delivery_ms` | `host_monotonic_hrtime` | `host_monotonic` | `false / true` | 80 | 0.1276 | 0.1982 | 0.2581 |
| `analysis_running` | `window_eval_compute_ms` | `host_perf_counter` | `host_monotonic` | `false / true` | 40 | 0.0513 | 0.1080 | 0.1209 |
| 全部三态 | `device_sampling_to_host_result_uncalibrated` | `device_vs_host_uncalibrated` | `cross_clock_uncalibrated` | `true / false` | 0 | `null` | `null` | `null` |

## 5. 只读资料核对器与 7 组负例对照

- `emberlab verify-online` 对本次回环资料包返回软件核对退出码 `0`，启用 `--require-hardware` 门禁返回退出码 `1`（拒绝将回环标为真机通过）。
- 全部 7 组受控负例（跨未校准时钟输出数值延迟、伪造 `real_hardware_paired` 缺必填真机档案、采样结束前更新不足 2 次、故障期间上游阻塞、断连恢复发生静默拼接、自定性能验收阈值、三态采样间隔不一致）均 **7/7 精准 fail-closed 拒收**。

## 6. 明确列出的未验证证据（Issue #24 保持 Open）

1. **A3 实机在线计算（未验证）**：真实 MCU + 普通传感器持续采样下，经真实 VS Code 宿主与外部 MCP 客户端在采样结束前观察至少两个不同窗口更新，并验证前台忙、真实关闭 Live Watch 面板与真实退出外部 AI 对话后任务持续推进。
2. **A5 实机断连与故障隔离（未验证）**：真实探针/MCU 物理断连重连、重新刷写真实固件 ELF、慢消费者真实积压、任务异常与 Lab 退出时核对真实探针采样及波形显示零阻塞。
3. **真实硬件台架三态性能基线与验收门槛（未验证）**：真实硬件下 `lab_disabled` / `subscribe_only` / `analysis_running` 的吞吐、延迟、内存与 CPU 基准尚未实测，正式性能验收阈值待实机基线完成后确定。
4. **Windows 真实桌面宿主实机联调（未验证）**：Windows 自动化验证以 GitHub Actions `windows-latest` CI 为准，Windows 实机联调另验。

## 7. 复现命令

```bash
uv run --locked ruff check .
uv run --locked pytest -v tests/test_online_verification.py
EMBERPROBE_UPSTREAM_T19_DEV_DIR=/tmp/ep-dev-t11-t19 \
EMBERPROBE_UPSTREAM_T19_BASE_DIR=/tmp/ep-base-48c61bce \
  uv run --locked pytest -v tests/test_online_verification.py
uv run --locked python scripts/verify_online_analysis_t23.py \
  --dev-dir /tmp/ep-dev-t11-t19 \
  --base-dir /tmp/ep-base-48c61bce \
  --burst-frames 80 --interval-ms 5.0 \
  --output docs/evidence/t23-online-benchmark-loopback.json
```
