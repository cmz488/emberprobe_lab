# 真机原始样本核对与实测资料包操作说明（A1 / A2）

对应 Issue `#14`（`v0.1 T13`）、[v0.1 MVP 规格](../specs/v0.1-mvp.md) A1/A2 与[项目计划书](../../EmberProbe-Lab-项目计划书.md)第 7 节。

> **只读安全边界**：本流程**仅读取已授权的采样与归档记录**，不调用探针或硬件设备、不配置或启停采样、不修改图表监视列表或曲线布局，也不向 MCU 执行任何写入。没有真实 MCU 与普通传感器成对证据时，报告一律标记 `hardware_verified = false`（`A1=unverified`、`A2=unverified`），严禁以无硬件回环或离线夹具代替真机验收。

## 1. 核对目标与通过门禁

| 验收项 | 核验内容 | 失败 / 未验证条件 |
| --- | --- | --- |
| **A1 实机接入** | 1. 真实 MCU、普通传感器、固件、上游构建（含与正式版差异）与工况档案齐全；<br>2. 同时订阅至少一个图表已显示通道（`chart_visible=true`）和至少一个未显示/隐藏通道（`chart_visible=false`），且两者持续收到多拍更新；<br>3. 订阅前后 Live Watch 面板、监视列表、侧栏列表与曲线显隐布局完全不变；<br>4. 显式声明 `independent_of_chart_ui=true`。 | 任一布局字段变动、缺显示或隐藏通道、更新不足、非真机来源（标记 `unverified`）或真机档案含缺失/占位值（标记 `failed`）。 |
| **A2 原始数据核对** | 1. 冻结共同时间区间快照（后续新批次不改变冻结内容）；<br>2. 仅通过公开归档格式（`variables.exportCsv` CSV 或 `lab.history.query` / `RecordedDataset` JSON）逐通道核对，**不依赖上游私有二进制归档布局**；<br>3. 核验样本数量、按原始类型比对数值、时间来源/角色/单位一致性、时间精度容差、同时间戳重复样本完整保留与断点边界保留。 | 出现任意未解释丢样（`unexplained_drop > 0`）、同时间戳重复样本被折叠、未解释多出样本（如重传重复计数）、数值偏差、非法用 0 替代缺失、时钟来源/单位不匹配、时间差超精度容差或丢失上游断点标记。 |

## 2. 可复用实测资料包格式（`verification_bundle.json`）

真实台架采样完成后，开发者只需将 Lab 导出的只读记录与上游独立导出的公开原始归档（如 Live Watch / `variables.exportCsv` 导出的 CSV）放入同一目录，并编写清单 `verification_bundle.json`：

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
      "host_os": "Linux / Windows 具体版本",
      "vscode_version": "具体版本",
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

### 字段说明

- `evidence_origin`：仅当使用真实 MCU 与普通传感器的成对采样时填写 `"real_hardware_paired"`；本地回环填写 `"local_dev_copy_loopback"`，离线夹具填写 `"offline_fixture"`。
- `upstream_archive.format`：支持三种公开格式：
  - `"emberprobe_csv"`：EmberProbe 公开导出 CSV（UTF-8 BOM、`.mmmZ`/`.uuuuuuZ` 微秒 ISO 时间戳、`var [type]` 列头、空单元格保留不补零）；
  - `"lab_history_query"`：Bridge 公开接口 `lab.history.query` 的 JSON 响应（可覆盖未在图表监视列表中的隐藏通道）；
  - `"recorded_json"`：标准 `RecordedDataset` JSON 文件。
- `comparison_config.channel_map`：若归档列名存在多类型同名列或自定义别名，显式映射 `{"lab_channel_id": "archive_column_name"}`。

## 3. 执行与复现命令

### 3.1 对实测资料包执行只读核对（CLI 入口）

```bash
# 仅验证软件核对并导出 JSON + Markdown 差异与质量报告
uv run --locked emberlab verify-raw path/to/verification_bundle.json \
  --output /tmp/raw-report.json \
  --markdown /tmp/raw-report.md

# 启用真机验收门禁（若 hardware_verified != true 则返回退出码 1）
uv run --locked emberlab verify-raw path/to/verification_bundle.json \
  --require-hardware
```

### 3.2 对本地隔离上游开发副本执行无硬件回环验证（不硬编码路径）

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

### 3.3 Python 编程入口

```python
from emberlab import load_verification_bundle, render_raw_verification_markdown, verify_bundle

bundle = load_verification_bundle("path/to/verification_bundle.json")
report = verify_bundle(bundle)
print(report.overall_status, report.hardware_verified)
markdown = render_raw_verification_markdown(report)
```
