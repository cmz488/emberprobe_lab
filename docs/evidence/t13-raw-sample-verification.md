# v0.1 T13 原始样本核对与无硬件回环验证证据

对应 Issue `#14`（验收关联 `A1`、`A2`；**本任务 PR 仅使用 `Refs #14`，不关闭 Issue**）。

> **真机验收状态声明**：当前环境无真实 MCU 与普通传感器硬件，本记录全程基于本地隔离上游开发副本的真实采样与归档链路执行无硬件回环软件验证：`hardware_executed = false`、`hardware_verified = false`、`a1_hardware_status = "unverified"`、`a2_hardware_status = "unverified"`、`real_credentials_used = false`、`permissions_modified = false`、`private_archive_layout_used = false`。**绝不以无硬件回环或夹具代替 A1/A2 实机验收。**

## 1. 上游构建、基线对照与验证范围

| 项目 | 记录值 |
| --- | --- |
| 上游基线仓库 | `BakeSheep/EmberProbe-MCU-Flash-Debug` |
| 上游基线提交 | `48c61bceabec9080f1e44303199e3cc0ba06beb1`（14 文件 SHA-256 指纹已核验，确认不含 `lab.*` 路由） |
| 开发副本构建 | `v0.9.7 beta` + [0001-t11-lab-independent-stream-subscription.patch](../../upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch) |
| 与正式版差异 | 上游基线 `48c61bce` 及正式版均未包含 `lab.subscribe` / `lab.pull` / `lab.history.query` / `lab.unsubscribe` 独立订阅路由 |
| 验证路径 | 真实 `EmberProbeBridgeProbe` 发现 -> `AgentBridge` / `AgentService` / `createAgentRoutes` / `AgentOperations` -> `LiveWatchController` / `batchedFrameDelivery` -> 同步写入 `SamplingArchive` 与 `LabStreamService` -> Python `HttpBridgeRpcClient` / `BridgeLiveSource` / `LiveDataStream` / `Run.freeze_window` -> 对照公开 `variables.exportCsv` CSV 与公开 `lab.history.query` JSON |
| 私有归档布局依赖 | **零依赖**（仅消费上游公开导出的 CSV 与公开 Bridge JSON 接口，不读取 `samples.bin` 内部二进制格式） |
| 操作与复现手册 | [docs/design/raw-sample-verification.md](../design/raw-sample-verification.md) |
| 结构化回环证据 | [docs/evidence/t13-raw-verification-loopback.json](./t13-raw-verification-loopback.json) |

## 2. 回环正向核对结果摘要

| 核对维度 | 公开 `variables.exportCsv` 对照（图表可见 + 隐藏曲线） | 公开 `lab.history.query` 对照（全 4 通道含非图表隐藏通道） |
| --- | --- | --- |
| 覆盖通道 | `motor_speed`（显示，`f32`）、`hidden_curve_var`（隐藏曲线，`u32`） | `motor_speed`（显示）、`hidden_curve_var`（隐藏曲线）、`motor_current`（非图表隐藏，`f32`）、`fault_flag`（非图表隐藏，`bool`） |
| 图表布局不变性 | `unchanged = true`（`watch.list`、`chart.panels.list`、`curve_visibility` 零改动） | `unchanged = true` |
| 冻结共同区间 | `[1735171200005.0, 1735171200051.0] ms`（冻结后追加 `t=1735171200060.0` 新样本不改变快照） | `[1735171200005.0, 1735171200051.0] ms` |
| 重传幂等去重 | 重放初始游标去重 5 批，冻结窗口零重复样本 | 同左 |
| 每通道样本数（Lab / 归档 / 匹配） | `6 / 6 / 6` | `6 / 6 / 6` |
| 同时间戳重复样本保留 | `2 / 2`（`same_timestamp_preserved = true`） | `2 / 2`（`same_timestamp_preserved = true`） |
| 时间来源与精度 | `host_monotonic_aligned` / `host_received` / `ms`；亚微秒样本最大时间差 `0.000488 ms <= 0.001 ms` | 同源；最大时间差 `0.0 ms <= 1e-6 ms` |
| 最大数值偏差 | `0.0` | `0.0` |
| 断点边界与质量标记 | 保留 `discontinuous`（`backlog_dropped`），`unexplained_drop = 0` | 保留 `discontinuous`（`backlog_dropped`），`unexplained_drop = 0` |
| 软件核对 / 真机验收 | 软件通过 / **真机未验证（`unverified`）** | 软件通过 / **真机未验证（`unverified`）** |

## 3. 故障注入独立对照（6/6 精准拒收）

| 故障注入用例 | 注入方式 | 预期与实际结果 |
| --- | --- | --- |
| `unexplained_single_drop` | 在冻结窗口中静默删除 1 条常规样本 | 判失败（`unexplained_drop_count = 1`） |
| `collapsed_same_timestamp_duplicate` | 折叠同时间戳双帧中的第 2 条样本 | 判失败（`same_timestamp_preserved = false`，`unexplained_drop_count = 1`） |
| `value_perturbation` | 对首样本数值注入 `+1.25` 偏差 | 判失败（`value_mismatch_count = 1`） |
| `extra_duplicate_sample` | 注入 1 条重复计数样本 | 判失败（`unexplained_extra_count = 1`） |
| `chart_layout_mutated` | 篡改订阅后 `chart_watch_names` 加入隐藏通道 | A1 判失败（`layout_diff.unchanged = false`） |
| `timestamp_precision_violation` | 将归档首样本时间戳偏移 `+0.05 ms`（超 `0.001 ms` 容差） | A2 判失败（精度越界/未对齐拒收） |

## 4. 待补齐的真机验收项（Issue #14 保持 Open）

- 尚未取得真实 MCU 与普通传感器（如温度、编码器、电流等）的成对实机采样与上游独立归档导出。
- 尚未在真实 VS Code + 兼容 EmberProbe 构建下完成 A1（显示/隐藏通道持续更新且图表布局不变）实机留证。
- 尚未在真实硬件连续采样会话下完成 A2（冻结共同区间与上游原始归档逐点一致、零未解释丢样）实机签收。
- 后续获得真实台架成对记录后，可直接按 [docs/design/raw-sample-verification.md](../design/raw-sample-verification.md) 组装 `verification_bundle.json` 并运行 `uv run --locked emberlab verify-raw <bundle> --require-hardware` 完成签收。
