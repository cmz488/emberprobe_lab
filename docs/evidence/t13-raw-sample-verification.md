# v0.1 T13 原始样本核对与无硬件回环验证证据

对应 Issue `#14`（验收关联 `A1`、`A2`；**本任务 PR 仅使用 `Refs #14`，不关闭 Issue**）。

> **真机验收状态声明**：当前环境无真实 MCU 与普通传感器硬件，本记录全程基于本地隔离上游开发副本的真实采样与归档链路执行无硬件回环软件验证：`hardware_executed = false`、`hardware_verified = false`、`a1_hardware_status = "unverified"`、`a2_hardware_status = "unverified"`、`real_credentials_used = false`、`permissions_modified = false`、`private_archive_layout_used = false`。**绝不以无硬件回环、同源缓存或夹具代替 A1/A2 实机验收。**

## 1. 上游构建、基线对照与独立归档覆盖范围

| 项目 | 记录值 |
| --- | --- |
| 上游基线仓库 | `BakeSheep/EmberProbe-MCU-Flash-Debug` |
| 上游基线提交 | `48c61bceabec9080f1e44303199e3cc0ba06beb1`（14 文件 SHA-256 指纹已核验，确认不含 `lab.*` 路由） |
| 开发副本构建 | `v0.9.7 beta` + [0001-t11-lab-independent-stream-subscription.patch](../../upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch) |
| 与正式版差异 | 上游基线 `48c61bce` 及正式版均未包含 `lab.subscribe` / `lab.pull` / `lab.history.query` / `lab.unsubscribe` 独立订阅路由 |
| 独立归档验证路径 | 真实 `EmberProbeBridgeProbe` 发现 -> `AgentBridge` / `AgentService` / `createAgentRoutes` / `AgentOperations` -> `LiveWatchController` / `batchedFrameDelivery` -> 同步写入 `SamplingArchive` 与 `LabStreamService` -> Python `HttpBridgeRpcClient` / `BridgeLiveSource` / `LiveDataStream` / `Run.freeze_window` -> 对照公开 `variables.exportCsv` 独立 CSV 归档（`historyTruncated = false`） |
| 独立归档覆盖范围 | `variables.exportCsv` 独立 CSV 归档覆盖图表监视通道（显示通道 `motor_speed` + 隐藏曲线 `hidden_curve_var`）；**非图表隐藏通道 `motor_current` 与 `fault_flag` 当前不在图表 CSV 归档中，仅有同源 `lab.history.query` 辅助对照（`same_source_auxiliary`，不作为独立归档通过 A2）** |
| 私有归档布局依赖 | **零依赖**（仅消费上游公开导出的 CSV 与公开 Bridge JSON 接口，不读取 `samples.bin` 内部二进制格式） |
| 操作与复现手册 | [docs/design/raw-sample-verification.md](../design/raw-sample-verification.md) |
| 结构化回环证据 | [docs/evidence/t13-raw-verification-loopback.json](./t13-raw-verification-loopback.json) |

## 2. 回环正向核对与同源辅助对照摘要

| 核对维度 | 独立归档核对：`variables.exportCsv`（连续区间 `[5.0, 16.0] ms`） | 同源辅助对照：`lab.history.query`（含断点区间 `[5.0, 51.0] ms`） |
| --- | --- | --- |
| 归档独立性分类 | `independent_upstream_export`（`independent_archive_verified = true`） | `same_source_auxiliary`（`independent_archive_verified = false`，**不能通过独立 A2**） |
| 覆盖通道 | `motor_speed`（显示，`f32`）、`hidden_curve_var`（隐藏曲线，`u32`） | `motor_speed`、`hidden_curve_var`、`motor_current`（非图表隐藏，`f32`）、`fault_flag`（非图表隐藏，`bool`） |
| 截断与会话校验 | `historyTruncated = false`，`session_id_match = true`（`sess-live-1`） | `truncated = false`，`session_id_match = true`（`sess-live-1`） |
| 图表布局与可见性交叉校验 | `layout_unchanged = true`、`visibility_matches_layout = true` | `layout_unchanged = true`、`visibility_matches_layout = true` |
| 冻结窗口不可变与重传去重 | 冻结后追加 `t=1735171200060.0` 不变；重放游标去重 5 批零重复样本 | 同左 |
| 每通道样本数（Lab / 归档 / 匹配） | `4 / 4 / 4`（首尾单边排除 0） | `6 / 6 / 6`（首尾单边排除 0） |
| 同时间戳重复样本保留 | `2 / 2`（`same_timestamp_preserved = true`） | `2 / 2`（`same_timestamp_preserved = true`） |
| 时间来源与精度 | `host_monotonic_aligned` / `host_received` / `ms`；声明与实测精度均为 `0.001 ms`，亚微秒最大时间差 `0.000488 ms <= 0.001 ms` | 同源；可辩护精度 `0.001 ms`，最大时间差 `0.0 ms <= 0.001 ms` |
| 最大数值偏差 | `0.0` | `0.0` |
| 断点边界与质量标记 | 无断点，`quality_flags = ["valid"]` | 逐条匹配 `discontinuous`（`backlog_dropped`），`point_comparison_passed = true`、`a2.passed = false`（同源辅助），`quality_flags = ["discontinuous", "insufficient"]` |
| 结论 | 独立软件核对通过 / **真机未验证（`unverified`）** | 仅辅助逐点一致 / **不作为独立归档通过 A2，真机未验证** |

## 3. 故障注入独立对照（9/9 精准拒收且绝不标 `valid`）

| 故障注入用例 | 注入方式 | 预期与实际结果 |
| --- | --- | --- |
| `unexplained_single_drop` | 在冻结窗口中静默删除 1 条常规样本 | 判失败（`unexplained_drop_count = 1`，不含 `valid`） |
| `collapsed_same_timestamp_duplicate` | 折叠同时间戳双帧中的第 2 条样本 | 判失败（`same_timestamp_preserved = false`，`unexplained_drop_count = 1`） |
| `value_perturbation` | 对首样本数值注入 `+1.25` 偏差 | 判失败（`value_mismatch_count = 1`，不含 `valid`） |
| `extra_duplicate_sample` | 注入 1 条重复计数样本 | 判失败（`unexplained_extra_count = 1`，含 `invalid` 且不含 `valid`） |
| `chart_layout_mutated` | 篡改订阅后 `chart_watch_names` 加入隐藏通道 | A1 判失败（`layout_diff.unchanged = false`） |
| `timestamp_precision_violation` | 将归档首样本时间戳偏移 `+0.05 ms`（超 `0.001 ms` 容差） | A2 判失败（精度越界/未对齐拒收） |
| `history_truncated_rejected` | 将 CSV 归档置 `history_truncated = true` | A2 判失败（含 `insufficient` 且不含 `valid`） |
| `session_id_mismatch_rejected` | 将归档 `session_id` 改为 `sess-mismatch` | A2 判失败（`session_id_match = false`，含 `invalid`） |
| `csv_lacks_boundary_metadata_rejected` | 将含 `backlog_dropped` 断点的 Lab 窗口对照不携断点元数据的 CSV | A2 判失败（`all_boundaries_preserved = false`，含 `discontinuous` + `insufficient`） |

## 4. 待补齐的真机验收项（Issue #14 保持 Open）

- 尚未取得真实 MCU 与普通传感器（如温度、编码器、电流等）的成对实机采样与上游独立归档导出。
- 尚未在真实 VS Code + 兼容 EmberProbe 构建下完成 A1（显示/隐藏通道持续更新、布局不变与 14 项实机档案齐全）实机留证。
- 尚未在真实硬件连续采样会话下完成 A2（冻结共同区间与上游独立原始归档逐点一致、零未解释丢样）实机签收。
- 后续获得真实台架成对记录后，按 [docs/design/raw-sample-verification.md](../design/raw-sample-verification.md) 组装 `verification_bundle.json` 并运行 `uv run --locked emberlab verify-raw <bundle> --require-hardware` 完成签收。
