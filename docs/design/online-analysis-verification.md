# 在线分析时间线、故障隔离与三态性能对照只读核对指南（A3 / A5）

对应 Issue `#24`（`v0.1 T23`）、[v0.1 MVP 规格](../specs/v0.1-mvp.md) A3/A5 与[项目计划书](../../EmberProbe-Lab-项目计划书.md)第 18、20 节。

> **只读与真机红线**：`emberlab verify-online` 与 `emberlab.online_verification` 严格执行**只读核对**，不调用真实设备、不触碰真实凭据、不修改采样配置，也**绝不自定实测性能验收阈值**。无真实 MCU 与普通传感器实机证据时，综合状态一律为 `software_verified_hardware_unverified`（`hardware_verified = false`、`a3.hardware_status = "unverified"`、`a5.hardware_status = "unverified"`），启用 `--require-hardware` 门禁时返回退出码 `1`。

## 1. 核对维度与 fail-closed 门禁

| 维度 | 核对内容 | 拒收 / 未验证条件 |
| --- | --- | --- |
| **A3 在线计算时间线** | 1. 真实采样结束前经现有 EmberProbe MCP 白名单工具（`lab_status` / `lab_start` / `lab_execute` / `lab_results` / `lab_interrupt` / `lab_restart` / `lab_stop`）观察到至少 **2 个不同窗口**的更新（`sampling_active_at_observation = true` 且观察时刻早于采样结束时刻，窗口 ID 与 `(task_id, result_sequence)` 不重复）；<br>2. 记录并交叉核验 **前台忙**、**Live Watch 面板关闭**（`independent_of_chart_ui = true`）与 **独立 MCP 客户端对话退出并重连**三阶段后台任务持续更新（阶段起止与重连时间落于采样区间内、`observed_window_ids` 必须来自真实更新且 `updates_during_phase` 与时间窗及阶段标签一致）；<br>3. 显式区分宿主观察时钟（`host_wall_utc` / `host_monotonic`）与样本时钟（`host_monotonic_aligned` / `device_monotonic`）；<br>4. 使用真实独立实时订阅（`live_subscription_used = true`、`csv_polling_masquerade = false`）。 | 采样结束前不同窗口更新不足 2 次、工具名不在 T19 白名单、重复窗口或阶段时间/窗口 ID 交叉核对失败、使用 CSV/有限采样轮询伪装、任一持续阶段无更新或面板关闭未独立、未标注时钟来源、或声称 `real_hardware_paired` 但缺失/含占位 14 项实机档案。 |
| **A5 故障注入与上游隔离** | 覆盖全部 4 类必填场景：<br>1. `backlog_gap`（慢消费者积压与采样缺口，显式声明合法 `gap_policy` 且显式保留 `missing_sample_count` 字段，未知缺失样本数填 `null`）；<br>2. `disconnect_recovery`（真实传输断开 `BRIDGE_UNAVAILABLE` 与/或会话/固件切换 `SESSION_CHANGED` 暂停 `awaiting_reconfirm`、过期可见、拒绝未确认恢复、人工核对确认开启不同于 `previous_segment` 的新分段并产出 `new_segment_result_count >= 1` 条结果且零静默拼接）；<br>3. `task_exception`（任务脚本异常仅目标任务转 `failed`、保留最后有效时间、兄弟任务不受影响）；<br>4. `lab_exit`（Lab 正常退出释放订阅、强杀无孤儿进程残留、上游原采样持续推进）。 | 缺少任一场景或必填字段、故障未定位、确认恢复分段未新建或无结果产出、发生跨会话静默拼接、未拒绝盲恢复、存在孤儿进程，或任一场景出现 `upstream_sampling_blocked = true` / 故障后上游采样未推进（`< 2` 样本）。 |
| **三态性能对照** | 在**完全一致且非空的固件、通道集合与目标采样配置**下对照：<br>1. `lab_disabled`（未启用 Lab）<br>2. `subscribe_only`（仅订阅）<br>3. `analysis_running`（运行分析）<br>逐态显式记录全部必填指标：有效吞吐（并与样本/时长自洽，配置频率仅作参考）、分段延迟（`clock_source`/`time_source_role`/`clock_calibrated`/`cross_clock_domain` 全部显式且与 `benchmark.clock_domains` 一致）、缺口、重复、未读积压、RSS 内存（总峰值与分量一致）、CPU 与上游阻塞状态。 | 三态条件不一致或缺失必填指标/时钟布尔/空时钟域、吞吐或 RSS 自洽性失败、跨未校准时钟域却输出数值延迟（违反时钟未校准仅比较同源分段延迟规则）、自定未实测通过阈值（`enforced_thresholds` 非空）、或任一状态上游阻塞。 |

## 2. 时钟来源区分与性能阈值原则

1. **区分时钟来源**：
   - 上游宿主帧分发耗时使用上游进程单调时钟（`host_monotonic_hrtime`）；
   - Lab 拉取往返与单窗口计算耗时使用 Python 单调时钟（`host_perf_counter`）；
   - 样本时间戳按上游契约标注来源与角色（如 `host_monotonic_aligned` / `host_received`）；
   - 跨未校准时钟域（如设备采样时钟 vs 宿主墙钟）的端到端延迟必须标记 `cross_clock_domain = true`、`clock_calibrated = false` 且全部统计分位数为 `null`，核对器对任何跨未校准时钟给出数值的报告直接判失败。
2. **禁止自定实测验收阈值**：
   - 规格明确要求“性能阈值待基准实测后确定”。
   - 本核对器固定保持 `thresholds_enforced = false` 与 `threshold_policy = "deferred_until_real_hardware_baseline"`，仅客观输出三态指标分布及相对基准的变化量；功能正确性底线（数据缺口记录、会话隔离、上游采样不受阻塞）则始终强制校验。

## 3. 只读实测资料包格式（`online_verification_bundle.json`）

```json
{
  "schema_version": 1,
  "bundle_id": "real-bench-t23-001",
  "capture_profile": {
    "evidence_origin": "real_hardware_paired",
    "mcu": "STM32F407VGT6",
    "sensor": "NTC-10k 温度传感器",
    "probe": "CMSIS-DAP",
    "firmware": "bench.elf@<12位以上sha256>",
    "upstream_build": {
      "repo": "BakeSheep/EmberProbe-MCU-Flash-Debug",
      "baseline_commit": "48c61bceabec9080f1e44303199e3cc0ba06beb1",
      "version_label": "v0.9.7 beta",
      "patch_or_commit": "t11+t19 补丁或上游提交",
      "diff_from_official_release": "说明与上游正式版接口差异"
    },
    "sampling_conditions": {
      "operating_condition": "台架实测工况说明",
      "configured_interval_ms": 5.0,
      "clock_source": "host_monotonic_aligned",
      "time_source_role": "host_received",
      "time_unit": "ms",
      "host_os": "Linux / Windows 具体版本",
      "vscode_version": "1.96.x",
      "emberlab_version": "0.1.0"
    }
  },
  "timeline": { "...": "A3 采样起止、MCP 窗口更新列表与前台忙/面板关闭/对话结束阶段" },
  "fault_scenarios": [ "...": "A5 四类故障注入与上游非阻塞证据" ],
  "benchmark": {
    "threshold_policy": "deferred_until_real_hardware_baseline",
    "enforced_thresholds": {},
    "clock_domains": {
      "host_monotonic_hrtime": "host_monotonic",
      "host_perf_counter": "host_monotonic"
    },
    "lab_disabled": { "...": "未启用 Lab 指标" },
    "subscribe_only": { "...": "仅订阅指标" },
    "analysis_running": { "...": "运行分析指标" }
  }
}
```

## 4. 复现与核对命令

```bash
# 1. 对实测资料包执行只读核对（不访问真实硬件）
uv run --locked emberlab verify-online path/to/online_verification_bundle.json \
  --output /tmp/t23-report.json \
  --markdown /tmp/t23-report.md

# 2. 启用真机签收门禁（未真机验证返回退出码 1）
uv run --locked emberlab verify-online path/to/online_verification_bundle.json \
  --require-hardware --json

# 3. 使用本地隔离上游 T11+T19 开发副本执行无硬件回环全流程与三态基准
uv run --locked python scripts/verify_online_analysis_t23.py \
  --dev-dir /tmp/ep-dev-t11-t19 \
  --base-dir /tmp/ep-base-48c61bce \
  --burst-frames 80 \
  --interval-ms 5.0 \
  --output docs/evidence/t23-online-benchmark-loopback.json \
  --markdown /tmp/t23-online-report.md

# 4. 无需上游开发副本的跨平台纯 Python 回环验证
uv run --locked python scripts/verify_online_analysis_t23.py \
  --burst-frames 40 \
  --output /tmp/t23-py-loopback.json
```
