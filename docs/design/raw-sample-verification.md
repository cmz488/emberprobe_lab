# 真机原始样本核对与实测资料包操作说明（A1 / A2）

对应 Issue `#14`（`v0.1 T13`）、[v0.1 MVP 规格](../specs/v0.1-mvp.md) A1/A2 与[项目计划书](../../EmberProbe-Lab-项目计划书.md)第 7 节。

> **只读安全边界**：本流程**仅读取已授权的采样与归档记录**，不调用探针或硬件设备、不配置或启停采样、不修改图表监视列表或曲线布局，也不向 MCU 执行任何写入。没有真实 MCU 与普通传感器成对证据、或缺少上游独立原始归档时，报告一律标记 `hardware_verified = false`，严禁以无硬件回环、同源缓存或离线夹具代替真机验收。

## 1. 核对目标与门禁规则

| 验收项 | 核验内容 | 失败 / 未验证条件 |
| --- | --- | --- |
| **A1 实机接入** | 1. 真实 MCU、普通传感器、探针、固件、上游构建（仓库、基线、版本、补丁与正式版差异）、工况、目标间隔及宿主/VS Code/Lab 版本全部 14 项必填档案齐全且无占位值；<br>2. 同时订阅至少一个图表已显示通道和至少一个未显示/隐藏通道，且两者持续收到多拍更新；<br>3. 订阅前后 Live Watch 面板、监视列表、侧栏列表与曲线显隐布局完全不变，且 `channel_visibility` 与布局快照交叉一致（无别名碰撞）；<br>4. 显式声明严格布尔值 `independent_of_chart_ui = true`。 | 任一布局字段变动、可见性声明与布局不一致、别名碰撞、缺显示或隐藏通道、更新不足、非真机来源（标记 `unverified`）或真机 14 项档案含缺失/占位值（标记 `failed`）。 |
| **A2 原始数据核对** | 1. **归档独立性门禁**：仅上游独立导出（如 `variables.exportCsv` CSV，或具备非占位 `independent_source_proof` 且路径/哈希不同于 Lab 记录的 `recorded_json`）可通过独立 A2 与 `hardware_verified`；`lab.history.query` 与 `lab.pull` 同源仅作 `same_source_auxiliary` 辅助对照；同路径或同内容自比直接拒收（`self_comparison_rejected`）；<br>2. **会话与截断门禁**：归档必须携带与 Lab 一致的 `session_id` 且 `history_truncated = false`；<br>3. **对称共同区间门禁**：双方对称切分共同区间，报告区间外排除样本数，任何单边首尾差异 fail-closed 拒收；<br>4. **逐点与时间精度门禁**：按原始类型比对值、保留同时间戳重复样本、ISO 时间戳拒绝 `>6` 位小数静默截断，默认容差不优于实测最粗精度；<br>5. **断点与大间隔门禁**：双方断点按 `kind` + 时间容差 + `reason` 逐条比对；CSV 不携带断点元数据时若 Lab 含断点则报边界证据不足不通过；未标记异常大间隔直接失败；<br>6. **无矛盾质量标记**：失败通道与失败 A2 绝不包含 `valid`，且永不为空。 | 出现任意未解释丢样、截断归档、会话不一致/缺失、同源或自比归档、单边首尾裁剪差异、同时间戳折叠、未解释多出样本、数值偏差、非法补零、时钟来源/单位不匹配、精度违例、断点不匹配或未标记大间隔。 |

## 2. 上游公开归档覆盖范围与非图表隐藏通道说明

- **不依赖上游私有归档布局**：仅消费上游公开接口导出的 CSV（`variables.exportCsv` / Live Watch CSV）或公开 JSON，绝不读取 `samples.bin` 内部二进制格式。
- **CSV 空白行兼容**：公开 CSV 解析器跳过纯空白行，但任意非空行列数与表头不符、重复列名或别名碰撞均 fail-closed 报错。
- **图表监视通道 vs 非图表隐藏通道**：
  - 上游 `variables.exportCsv` 归档覆盖图表监视列表中的通道，包括**已显示通道**与**图表内隐藏曲线**（`curve_visibility[name] = true`），可作为独立原始归档完成 A2 核对。
  - 未加入图表监视列表的**非图表隐藏通道**当前不在图表 CSV 归档中；`lab.history.query` 遍历的是上游 `LabStreamService` 的同一订阅环形缓冲（与 `lab.pull` 同源），因此仅作为 `same_source_auxiliary` 辅助对照，**不能单独满足 A2 独立归档或 `hardware_verified` 要求**。

## 3. 可复用实测资料包格式（`verification_bundle.json`）

真实台架采样完成后，将 Lab 导出的只读记录与上游独立导出的公开 CSV 原始归档放入同一目录，并编写清单 `verification_bundle.json`（所有布尔字段须为严格 JSON `true`/`false`，不得使用字符串）：

```json
{
  "schema_version": 1,
  "bundle_id": "real-bench-stm32f4-ntc-001",
  "capture_profile": {
    "evidence_origin": "real_hardware_paired",
    "mcu": "STM32F407VGT6",
    "sensor": "NTC-10k 温度传感器",
    "probe": "CMSIS-DAP",
    "firmware": "thermal_bench.elf@<12位以上sha256>",
    "upstream_build": {
      "repo": "BakeSheep/EmberProbe-MCU-Flash-Debug",
      "baseline_commit": "48c61bceabec9080f1e44303199e3cc0ba06beb1",
      "version_label": "v0.9.7 beta",
      "patch_or_commit": "upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch",
      "diff_from_official_release": "正式版尚未包含 lab.* 独立订阅路由"
    },
    "sampling_conditions": {
      "operating_condition": "常温稳态 25 degC 后施加小幅加热阶跃",
      "configured_interval_ms": 5.0,
      "clock_source": "host_monotonic_aligned",
      "time_source_role": "host_received",
      "time_unit": "ms",
      "host_os": "Linux 6.x / Windows 11 具体版本",
      "vscode_version": "1.96.x",
      "emberlab_version": "0.1.0"
    }
  },
  "lab_source": {
    "recording_path": "lab_live_capture.json",
    "independent_of_chart_ui": true,
    "time_source_role": "host_received",
    "channel_visibility": {
      "temp_c": true,
      "hidden_pwm": false
    }
  },
  "layout_check": {
    "before": {
      "panel_ids": [1],
      "focused_panel_id": 1,
      "chart_watch_names": ["sensor.temp_c", "ctrl.hidden_pwm"],
      "sidebar_watch_names": [],
      "curve_visibility": { "ctrl.hidden_pwm": true }
    },
    "after": {
      "panel_ids": [1],
      "focused_panel_id": 1,
      "chart_watch_names": ["sensor.temp_c", "ctrl.hidden_pwm"],
      "sidebar_watch_names": [],
      "curve_visibility": { "ctrl.hidden_pwm": true }
    }
  },
  "upstream_archive": {
    "format": "emberprobe_csv",
    "path": "upstream_export.csv",
    "session_id": "sess-live-1",
    "clock_source": "host_monotonic_aligned",
    "time_source_role": "host_received",
    "time_unit": "ms",
    "timestamp_precision": 0.001,
    "history_truncated": false
  },
  "comparison_config": {
    "common_channels": ["temp_c", "hidden_pwm"],
    "start_time": 1735171200000.0,
    "end_time": 1735171210000.0,
    "value_abs_tol": 1e-6,
    "value_rel_tol": 1e-6
  }
}
```

## 4. 执行与复现命令

### 4.1 对实测资料包执行只读核对（CLI 入口）

```bash
# 仅验证软件核对并导出 JSON + Markdown 差异与质量报告
uv run --locked emberlab verify-raw path/to/verification_bundle.json \
  --output /tmp/raw-report.json \
  --markdown /tmp/raw-report.md

# 启用真机验收门禁（若 hardware_verified != true 则返回退出码 1）
uv run --locked emberlab verify-raw path/to/verification_bundle.json \
  --require-hardware
```

### 4.2 对本地隔离上游开发副本执行无硬件回环验证（不硬编码路径）

```bash
# 1. 准备只读基线 48c61bce 与应用 T11 补丁的隔离开发副本（均置于 /tmp）
git clone https://github.com/BakeSheep/EmberProbe-MCU-Flash-Debug.git /tmp/ep-base-48c61bce
git -C /tmp/ep-base-48c61bce checkout 48c61bceabec9080f1e44303199e3cc0ba06beb1
cp -a /tmp/ep-base-48c61bce /tmp/ep-dev-t11
git -C /tmp/ep-dev-t11 apply "$PWD/upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch"

# 2. 运行 T13 无硬件回环（真实 SamplingArchive + exportCsv + LabStreamService + BridgeLiveSource）
uv run --locked python scripts/verify_raw_samples_t13.py \
  --dev-dir /tmp/ep-dev-t11 \
  --base-dir /tmp/ep-base-48c61bce \
  --output /tmp/t13-loopback.json \
  --markdown /tmp/t13-loopback.md

# 3. 运行全量代码检查与回归（设环境变量时同时执行 T11/T13 本地开发副本回环集成）
uv run --locked ruff check .
EMBERPROBE_UPSTREAM_DEV_DIR=/tmp/ep-dev-t11 \
EMBERPROBE_UPSTREAM_BASE_DIR=/tmp/ep-base-48c61bce \
  uv run --locked pytest
```

### 4.3 Python 编程入口

```python
from emberlab import load_verification_bundle, render_raw_verification_markdown, verify_bundle

bundle = load_verification_bundle("path/to/verification_bundle.json")
report = verify_bundle(bundle)
print(report.overall_status, report.hardware_verified, report.a2.archive_independence)
markdown = render_raw_verification_markdown(report)
```
