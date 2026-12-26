# v0.1 T15 脚本提交、预处理自定义分析与运行固化验证记录

对应 Issue `#16`（验收 `A4`、`A6`、`A7`：在 T14 持久化 Kernel 之上实现临时代码与正式脚本提交执行、录制数据预处理与自定义分析、完整输入/代码/配置/依赖版本固化、编辑后快照独立性与失败执行可追溯）。

## 已验证范围（隔离测试工程本地实测）

- 本地实测环境：`Linux` / Python `3.12.12` / `ipykernel` / `jupyter-client` / `pyarrow` / `matplotlib` / `scipy` / `uv` 锁定环境（未安装任何新依赖）
- 本地全量验证结果：`uv run --locked ruff check .` 通过；`uv run --locked pytest` 全量 `304 passed, 3 skipped`（含本票新增 9 项测试全部通过）；`uv run --locked python scripts/smoke_install_and_doctor.py --output /tmp/t15-smoke.json` 通过（`passed=true`）
- 测试入口：
  - `tests/test_preprocessing_and_custom_analysis.py`（4 项预登记真值/容差与拒判单元测试，覆盖 `A6`）
  - `tests/test_script_submission_and_solidification.py`（5 项真实隔离工程 + 真实持久化 Kernel 与独立 `emberlab` 子进程端到端测试，覆盖 `A4` / `A6` / `A7`）
- 跨平台 CI（`.github/workflows/ci.yml`）：推送 PR 后由 GitHub Actions `ubuntu-latest` 与 `windows-latest` 双平台验证全量 `ruff check .`、`pytest` 及 `scripts/smoke_install_and_doctor.py`（以对应 PR Checks 链接为准）。

| 验收条目 | 实际验证覆盖内容 | 范围与结论 |
| --- | --- | --- |
| 临时代码与正式脚本提交及授权边界（A4） | 校验未初始化目录（`PROJECT_NOT_AUTHORIZED`）、工程外脚本/越界符号链接（`SCRIPT_OUT_OF_WORKSPACE`）、`.runtime` 内敏感文件（`SCRIPT_PATH_FORBIDDEN`）及篡改 `runs_dir`（`RUNS_DIR_OUT_OF_PROJECT`）均被拒绝；授权工程经 `submit_snippet` / `submit_script` / `emberlab submit` 在持久化 Kernel 执行并返回 `run_id`、`execution_id`、`stdout`、`stderr`、`result_text`、`custom_result` 与结构化异常，且与 `emberlab connect` 共享同一交互命名空间 | 隔离工程实测通过 |
| 录制数据预处理、自定义分析与完整固化（A6 / A7） | 对 `recorded_temperature_run.json` 执行 `remove_baseline`、`detrend_linear`、`moving_average`、`lowpass_filter`、`mask_outliers_mad` 与 `apply_custom_analysis`，数值命中预登记参考容差，缺测/无效/未知单位/断点/超奈奎斯特均显式报告限制；运行目录完整固化 `metadata.json`、`results.json`、`snapshot/code.py`、`snapshot/config.json`、`snapshot/lab.toml`、`snapshot/channels.toml`、`snapshot/experiment.toml`（存在时）、`snapshot/dependencies.json`、`snapshot/uv.lock`（存在时）、`input/recording.json`、`input/data.parquet`、`input/input_manifest.json`、`logs/{stdout.txt,stderr.txt,execution.json}` 与 `figures/*.png` | 隔离工程实测通过 |
| 编辑脚本快照独立与失败/中断/超时可追溯（A4 / A7） | 同一脚本原地编辑 V1 -> V2 -> 运行时异常 V3 -> 语法错误 V4 -> 副作用脚本 V5，逐文件校验 V1 目录下全部文件 SHA-256 零变动；运行时异常、语法错误、跨进程 `emberlab interrupt`（`interrupted`）与执行超时（`timeout`）均保留完整代码/输入/配置/依赖/日志/异常堆栈快照；停止后端后经 `list_runs` / `get_run_record` / `emberlab runs` 离线只读查验且绝不自动执行代码 | 隔离工程实测通过 |

## 明确列出的未验证证据（模拟不等于实测）

以下项目尚未在本次交付中实测，不以无硬件测试、内置录制样例或模拟结果替代：

1. **真实 MCU 硬件与真实传感器实测数据**：本票仅在隔离测试工程内使用仓库内置录制样例与已知真值合成数据，未触及真实设备、真实凭据、其他工程或现有用户服务；实机数据流与在线采集验证不构成本票实测通过证据。
2. **离线重放完整链路与后续票据能力**：本票完成运行快照固化与只读检视（`A7` 的快照保存前置），完整离线重放创建新运行并比对差异由 T21（Issue `#22`）交付，并行后台任务管理由 T16（Issue `#17`）交付，EmberProbe MCP 工具转发接入由 T19（Issue `#20`）交付。
3. **双平台 CI 实测**：Linux 本地已完成全量校验，Windows 平台实测须以本 PR 的 GitHub Actions `windows-latest` 任务实际通过结果为准。

## 复现命令

```bash
uv run --locked ruff check .
uv run --locked pytest -v tests/test_preprocessing_and_custom_analysis.py tests/test_script_submission_and_solidification.py
uv run --locked pytest
uv run --locked python scripts/smoke_install_and_doctor.py --output /tmp/t15-smoke.json
```
