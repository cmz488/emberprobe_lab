# v0.1 T24 跨平台复核与首版证据汇总

对应 Issue `#25`（验收 `A1–A14`；**本任务 PR 仅使用 `Refs #25`，不关闭 Issue**）。

> **发布门禁与真机声明**：当前仓库已完成 v0.1 软件链路、无硬件契约/回环验证及跨平台（Linux / Windows）普通 CI 验证，但**真实 MCU、普通传感器与教学台架实机验收尚未执行（`hardware_platforms_covered = []`、`release_ready = false`、`all_criteria_passed = false`、`release_status = "release_blocked_unverified_hardware"`）**。模拟数据、开发副本回环与普通 CI 均**不等于实测**，未满足全部实机证据前**明确禁止标为已发布通过**。

## 1. 本次交付清单

| 交付项 | 路径 | 说明 |
| --- | --- | --- |
| 首版跨平台与发布门禁核对模块 | [src/emberlab/release_evidence.py](../../src/emberlab/release_evidence.py) / [src/emberlab/_release_evidence_checks.py](../../src/emberlab/_release_evidence_checks.py) | 严格 fail-closed 解析、Linux/Windows 同录制规范 SHA-256 与数值容差比对、敏感路径/令牌脱敏扫描、A1–A14 完整性与防伪造发布门禁 |
| 只读发布门禁 CLI 子命令 | [src/emberlab/_cli_release.py](../../src/emberlab/_cli_release.py) / `emberlab verify-release <bundle> [--require-release-ready]` | 只读核对跨平台汇总包与 A1–A14 门禁，启用 `--require-release-ready` 时无实机证据返回退出码 `1` |
| 单平台安装启动与固定录制重放脚本 | [scripts/verify_cross_platform_t24.py](../../scripts/verify_cross_platform_t24.py) | 隔离临时工程内执行真实 CLI `init`/`doctor`/`start`/`status`/`submit`/`stop`/清空 `.runtime` 与删除源文件/`replay`/`report export`/`report verify`，输出脱敏 JSON（零硬件、零真实凭据） |
| 双平台比对与 A1–A14 汇总脚本 | [scripts/verify_release_evidence_t24.py](../../scripts/verify_release_evidence_t24.py) | 加载 Linux + Windows 脱敏重放证据，生成 A1–A14 汇总包与报告，并运行 7 组防伪造负例自检 |
| 跨平台 CI 流水线 | [.github/workflows/ci.yml](../../.github/workflows/ci.yml) | `ubuntu-latest` + `windows-latest` 执行全量测试、冒烟与固定录制重放并上传脱敏产物，`cross-platform-evidence-review` 作业自动下载双平台产物比对 SHA/数值并校验发布门禁 |
| T24 自动化测试套件 | [tests/test_release_evidence_t24.py](../../tests/test_release_evidence_t24.py) | 覆盖双平台正例、13 类篡改/泄漏拒收、防伪造门禁、CLI 退出码门禁与真实 CLI 固定录制重放 |
| 同步后的仓库说明与操作路径 | [README.md](../../README.md) | 清除过时 M0 占位描述，同步全部 v0.1 CLI 操作路径、上游补丁差异与未实机边界 |

## 2. 跨平台安装、启动与固定录制离线重放（待回填本 PR 双平台 CI 实跑产物）

- **Linux 本机实测**（`Linux 7.3.9-arch1-1 (x86_64)` / Python `3.12.12` / `emberprobe-lab 0.1.0`）：
  - `temperature_stats_replay`（`recorded_temperature_run.json`，规范 SHA-256 `7fe7d191a8d4660c...`）：`verdict = matched`、`temperature_mean_c = 25.0`、`moving_avg_last_c = 28.0`、父目录 SHA-256 零变动、零硬件访问。
  - `mechanical_damping_report_replay`（`recorded_mechanical_free_decay.json`，规范 SHA-256 `d1c15dd56e0690ca...`）：`verdict = matched`、`damping_ratio = 0.0468918642465`、`natural_freq_hz = 2.148524603074`、`ready_for_tuning = 0.0`。
  - `thermal_pid_report_replay`（`recorded_thermal_step_fit.json` `6368c596a89516d6...` + 留出 `recorded_thermal_step_holdout.json` `9d0b22c140c95533...`）：`verdict = matched`、`model_gain = 0.800442790776`、`model_tau = 2.203480471734`、`holdout_rmse = 0.0950342534028`、`best_candidate_iae = 18.86046200801`、`ranking_verified = true`。
- **Windows 与双平台 CI 对比**：当前开发主机为 Linux，不伪造 Windows 结果；分支推送后由 `.github/workflows/ci.yml` 在 `ubuntu-latest` 与 `windows-latest` 实跑并固化双平台脱敏证据与汇总包后回填本节。

## 3. 复现命令

```bash
uv run --locked ruff check .
uv run --locked pytest -v tests/test_release_evidence_t24.py
uv run --locked python scripts/verify_cross_platform_t24.py --output /tmp/t24-replay-local.json
```
