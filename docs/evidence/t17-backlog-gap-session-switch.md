# v0.1 T17 积压、丢样策略与跨会话分段恢复验证证据

对应 Issue `#18`（验收关联 `A5`；**本任务 PR 仅使用 `Refs #18`，不关闭 Issue**）。

> **真机验收状态声明**：当前环境无真实 MCU 与普通传感器硬件，本记录全程基于本地 `127.0.0.1` 无设备回环与 T10 共享契约夹具执行软件验证：`hardware_executed = false`、`hardware_verified = false`、`a5_hardware_status = "unverified"`、`real_credentials_used = false`、`permissions_modified = false`。**模拟与回环绝不等于实测，A5 实机项另验。**

## 1. 实现范围与模块入口

- 核心策略与分段恢复模块：[src/emberlab/stream_resilience.py](../../src/emberlab/stream_resilience.py)（公开导出 `LiveStreamTaskCoordinator`、`StreamPolicyConfig`、`RecoveryConfirmationRequest`、`RecoveryConfirmationRecord`、`TaskStatusSnapshot`、`TaskResultRecord`、`BacklogSnapshot`、`SkippedRangeRecord`、`BackfillAttemptRecord`、`GapEventRecord`、`StreamSegmentRecord`、`RecoveryConfirmationRequiredError`）。
- T12 实时流与契约扩展：[src/emberlab/bridge_contract.py](../../src/emberlab/bridge_contract.py)（新增 `BridgeHistoryQueryPage`、`parse_bridge_history_query_response`、错误详情游标/新会话字段透传与显式策略恢复提交 `commit_recovered_batches`）及 [src/emberlab/live_stream.py](../../src/emberlab/live_stream.py)（新增 `query_history`、`LiveHistoryQueryResult`、`commit_recovered_batches` 与严格校验固件/代次/时钟不变的 `resubscribe_same_session`）。
- 自动化测试套件：[tests/test_stream_resilience.py](../../tests/test_stream_resilience.py)。
- 本地无设备回环验证脚本：[scripts/verify_stream_resilience_t17.py](../../scripts/verify_stream_resilience_t17.py)。
- 结构化回环证据 JSON：[docs/evidence/t17-resilience-loopback.json](./t17-resilience-loopback.json)。

## 2. 同一缺口（缺少 `batch_seq=11`）策略与批处理对照结果

| 用例 | 策略 | `batch_size` | `task_state` | `pause_reason` | `is_stale` | 产出批次序列 | 关键可观察行为 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `latest_b1` | `latest` | `1` | `running` | `null` | `false` | `[10]`, `[12]`, `[13]` | 记录跳过范围 `[11, 11]`（`missing_sample_count=null`），结果带 `discontinuous`，`last_valid_sample_time=4.0` |
| `complete_ok_b1` | `complete` | `1` | `running` | `null` | `false` | `[10]`, `[11]`, `[12]`, `[13]` | 调用 `lab.history.query` 补读 `11` 成功，`coverage=1.0`，`quality_flags=["valid"]` |
| `complete_missing_b1` | `complete` | `1` | `paused` | `backfill_failed` | `true` | `[10]` | 历史缺失 `11` 立即暂停，旧结果过期可见，`last_valid_sample_time=1.0`，未处理 `12` |
| `complete_truncated_b1` | `complete` | `1` | `paused` | `backfill_failed` | `true` | `[10]` | 历史 `truncated=true` 按 fail-closed 判失败并暂停，旧结果标记 `stale` + `missing` |
| `stop_b1` | `stop` | `1` | `paused` | `gap_detected` | `true` | `[10]` | 首次缺口即暂停，不发起历史查询，保留 `last_valid_sample_time=1.0` |
| `latest_b2` | `latest` | `2` | `running` | `null` | `false` | `[12, 13]` | 批处理不改变缺失语义：显式丢弃缺口前未凑满的半批 `10`（`discarded_pending_seqs=[10]`）并记录跳过 `[11, 11]`，不静默拼接 `10` 与 `12` |
| `complete_ok_b2` | `complete` | `2` | `running` | `null` | `false` | `[10, 11]`, `[12, 13]` | 补读 `11` 后凑满两批，`coverage=1.0`，`quality_flags=["valid"]` |
| `complete_fail_b2` | `complete` | `2` | `paused` | `backfill_failed` | `true` | `[]` | 补读失败立即暂停，保留 `pending_batch_count=1` 积压可见，不强行凑批 `[10, 12]` |
| `stop_b2` | `stop` | `2` | `paused` | `gap_detected` | `true` | `[]` | 首次缺口立即暂停，保留 `pending_batch_count=1` 积压可见，不强行凑批 `[10, 12]` |

同时在单元测试中覆核了 `CURSOR_EXPIRED`、`discontinuous=True`（`backlog_dropped`）及 `missing=True` 样本（含同时间戳双样本按次序补齐）在三种策略与批处理组合下的完整行为，以及 `Latest` 同会话重订阅检测到固件变化时升级为 `awaiting_reconfirm` 的安全防线。

## 3. 超时、过期可见性与跨会话分段恢复核对

| 核对项 | 验证方式 | 结果 |
| --- | --- | --- |
| 长轮询超时与传输超时（`BRIDGE_TIMEOUT`） | T10 共享错误夹具 + 可控单调时钟 | `missing_sample_count = null`（不伪造缺失数），不触发缺口暂停；超过 `stale_after_s` 或传输超时时任务仍 `running` 且 `is_stale = true`、`quality_flags` 含 `"stale"`，保留 `last_valid_sample_time` 与 `last_valid_result_at`。有意沿用 T10 契约将 `BRIDGE_TIMEOUT`（`retry_same_cursor_safe=true`、`requires_user_reconfirm=false`）区分于真实断连（`BRIDGE_UNAVAILABLE`/`BRIDGE_RESPONSE_INVALID`），需人工升级时可调用 `report_disconnect()` |
| 同页前缀跳号、游标过期保留区间与原始重传摘要 | 单元测试回归矩阵 | 同页 `[10, 12]` 与首页 `[12, 14]` 均先原子提交前缀再准确计算 `(11, 11)`/`(13, 13)` 缺口并走逐批缺失语义；`CURSOR_EXPIRED`（`earliest != latest`）完整核对至 `latest` 区间且确认可恢复前不关闭旧订阅；`Latest` 仅以独立 `SessionBoundary` 标记断点，保留上游原始批次摘要确保后续重传幂等无冲突 |
| 断连、会话切换、固件变更（含同会话 ID）、历史清空与会话结束 | 契约夹具 + 本地 `127.0.0.1` HTTP 回环 | `session_ended` 先提交尾批再暂停；全部依赖任务转入 `awaiting_reconfirm`，旧结果标 `stale`；未确认调用 `resume_task`/`step_pull`、错误 `expected_session_id`/`expected_firmware`、复用旧会话/旧固件/旧代次或请求重启已 `stopped` 任务均 fail-closed 拒收 |
| 确认后分段恢复与零静默拼接 | 本地 `127.0.0.1` HTTP 回环 | `confirm_recovery` 封闭 `seg-001`（`values=[100.0]`）并开启独立 `seg-002`（`values=[250.0]`），`silent_stitching_occurred = false`，两段冻结窗口与结果独立可追溯；已 `stopped` 任务维持 `stopped`；`close()` 返回 `sampling_stopped = false` |
| 脚本异常隔离 | 单元测试注入 `ZeroDivisionError` | 仅异常任务转入 `failed` 并定位错误、保留最后有效时间，兄弟任务与上游流不受影响 |

## 4. 复现命令

```bash
uv run --locked pytest tests/test_stream_resilience.py tests/test_live_stream.py tests/test_bridge_contract.py -q
uv run --locked python scripts/verify_stream_resilience_t17.py --output docs/evidence/t17-resilience-loopback.json
```

## 5. 未验证证据与待补齐 A5 实机项（Issue #18 保持 Open）

- 尚未在真实 MCU + 普通传感器持续采样条件下注入慢消费者积压，实测核对上游采样吞吐与 Live Watch 图表不被 Lab 阻塞。
- 尚未在真实 MCU 物理断连重连、重新刷写固件（真实 ELF 变更）与重启采样会话下完成暂停、核对确认与分段恢复的实机签收。
- 尚未在真实 VS Code + 兼容 EmberProbe 构建下实测注入 Lab 脚本异常与 Lab 后端退出，验证上游原采样零中断与性能基线对照（留待 T23 联合实机验收）。
