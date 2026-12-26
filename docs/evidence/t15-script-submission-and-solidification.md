# v0.1 T15 脚本提交、预处理自定义分析与运行固化验证记录

对应 Issue `#16`（验收 `A4`、`A6`、`A7`：在 T14 持久化 Kernel 之上实现临时代码与正式脚本提交执行、录制数据预处理与自定义分析、完整输入/代码/配置/依赖版本固化、编辑后快照独立性与失败执行可追溯）。

## 已验证范围（Linux 本地 + GitHub Actions Linux / Windows 跨平台实测）

- 本地实测环境：`Linux-7.3.9-arch1-1-x86_64-with-glibc2.44` / Python `3.12.12` / `numpy 2.5.5` / `scipy 1.18.1` / `ipykernel 7.4.0` / `jupyter-client 8.10.0` / `pyarrow 27.0.0` / `matplotlib 3.11.2` / `uv` 锁定环境（未安装任何新依赖）
- 合并 `origin/main`（`8553bbc`，含 T17 `stream_resilience`）后本地全量验证结果：
  - `uv run --locked ruff check .`：全部通过；
  - 新增与修改文件控制流嵌套深度 AST 核查：全部 `<= 2`；
  - `uv run --locked pytest -q`：全量 `326 passed, 4 skipped`（含本票新增 13 项 T15 测试、T17 全部测试及既有全部测试）；
  - `uv run --locked python scripts/smoke_install_and_doctor.py --output /tmp/t15-smoke.json`：通过（`passed=true`）。
- 跨平台 CI 验证：GitHub Actions `.github/workflows/ci.yml`
  - `ubuntu-latest` 与 `windows-latest` 实跑全量 `ruff check .`、`pytest`（合并 T17 后全量含本票 13 项测试）与 `scripts/smoke_install_and_doctor.py`；
  - Windows + Linux 双平台实测通过记录（已合并 `origin/main` `8553bbc` 的代码提交 `026d270f046f5a2fd8b60dbff3a7ac302026b3b8`，4/4 全部通过）：
    - `push` Run [`51888173661`](https://github.com/cmz488/emberprobe_lab/actions/runs/51888173661)（`ubuntu-latest` Job [`160423104497`](https://github.com/cmz488/emberprobe_lab/actions/runs/51888173661/job/160423104497)、`windows-latest` Job [`160423104813`](https://github.com/cmz488/emberprobe_lab/actions/runs/51888173661/job/160423104813)）；
    - `pull_request` Run [`51888180695`](https://github.com/cmz488/emberprobe_lab/actions/runs/51888180695)（`ubuntu-latest` Job [`160423127702`](https://github.com/cmz488/emberprobe_lab/actions/runs/51888180695/job/160423127702)、`windows-latest` Job [`160423127435`](https://github.com/cmz488/emberprobe_lab/actions/runs/51888180695/job/160423127435)）。
  - 早期失败复盘与解决记录：初版推送的 `push` Run [`51886086056`](https://github.com/cmz488/emberprobe_lab/actions/runs/51886086056) 中 `ubuntu-latest` Job [`160416479304`](https://github.com/cmz488/emberprobe_lab/actions/runs/51886086056/job/160416479304) 在既有并发启动用例 `test_cli_concurrent_start_busy_restart_dead_kernel_and_no_home_pollution` 失败，根因为 `kernel_backend._is_lock_stale` 将刚创建尚未刷完 JSON 的 0 字节 `start.lock` 误判为死锁删除；提交 `83dbd69c762fd6097f7ede6384db65db297f2823` 增加 2s 宽限期后问题彻底解决，后续 `83dbd69`、`1e8880e` 与 `026d270` 双平台 CI 均全部通过。
- 测试入口：
  - `tests/test_preprocessing_and_custom_analysis.py`（6 项预登记真值/容差、全缺失参数校验、深拷贝不可变与拒判单元测试，覆盖 `A6`）
  - `tests/test_script_submission_and_solidification.py`（7 项真实隔离工程 + 真实持久化 Kernel 与独立 `emberlab` 子进程端到端及安全边界测试，覆盖 `A4` / `A6` / `A7`）

| 验收条目 | 实际验证覆盖内容 | 平台与结果 |
| --- | --- | --- |
| 临时代码与正式脚本提交及授权/文件边界（A4） | 校验未初始化目录（`PROJECT_NOT_AUTHORIZED`）、工程外脚本/输入/CLI `--config` 文件与越界符号链接（`SCRIPT_OUT_OF_WORKSPACE` / `INPUT_OUT_OF_WORKSPACE` / `CONFIG_OUT_OF_WORKSPACE`）、`.runtime` 内敏感文件（`SCRIPT_PATH_FORBIDDEN` / `INPUT_PATH_FORBIDDEN`）及篡改 `runs_dir`（`RUNS_DIR_OUT_OF_PROJECT`）均被拒绝；授权工程经 `submit_snippet` / `submit_script` / `emberlab submit` 在持久化 Kernel 执行并返回 `run_id`、`execution_id`、`stdout`、`stderr`、`result_text`、`custom_result` 与结构化异常，且与 `emberlab connect` 共享同一交互命名空间 | Linux / Windows 均通过 |
| 录制数据预处理、自定义分析与完整固化（A6 / A7） | 对 `recorded_temperature_run.json` 执行 `remove_baseline`（含全缺失输入前置参数校验）、`detrend_linear`、`moving_average`、`lowpass_filter`、`mask_outliers_mad` 与 `apply_custom_analysis`（含嵌套配置深拷贝防污染），数值命中预登记参考容差，缺测/无效/未知单位/断点/超奈奎斯特均显式报告限制；运行目录完整固化 `metadata.json`、`results.json`、`snapshot/code.py`、`snapshot/config.json`、`snapshot/lab.toml`、`snapshot/channels.toml`、`snapshot/experiment.toml`（存在时）、`snapshot/dependencies.json`、`snapshot/uv.lock`（存在时）、`input/recording.json`、`input/data.parquet`、`input/input_manifest.json`、`logs/{stdout.txt,stderr.txt,execution.json}` 与 `figures/*.png` | Linux / Windows 均通过 |
| 编辑脚本快照独立、准备异常恢复与只读安全边界（A4 / A7） | 同一脚本原地编辑 V1 -> V2 -> 运行时异常 V3 -> 语法错误 V4 -> 副作用脚本 V5，逐文件校验 V1 目录下全部文件 SHA-256 零变动；运行时异常、语法错误、跨进程 `emberlab interrupt`（`interrupted`）、执行超时（`timeout`）及已分配目录后的准备期异常均固化可追溯，只读 `runs` 目录准备失败保证 Kernel 恢复 `idle` 且不残留半成品；停止后端后经 `list_runs` / `get_run_record` / `emberlab runs` 离线只读查验，拒绝 `metadata.json` 绝对路径/`..`/符号链接越界并将损坏元数据转为结构化错误且绝不自动执行代码 | Linux / Windows 均通过 |

## 明确列出的未验证证据（模拟不等于实测）

以下项目尚未在本次交付中实测，不以无硬件测试、内置录制样例或模拟结果替代：

1. **真实 MCU 硬件与真实传感器实测数据**：本票仅在隔离测试工程内使用仓库内置录制样例与已知真值合成数据，未触及真实设备、真实凭据、其他工程或现有用户服务；实机数据流与在线采集验证不构成本票实测通过证据。
2. **离线重放完整链路与后续票据能力**：本票完成运行快照固化与只读检视（`A7` 的快照保存前置），完整离线重放创建新运行并比对差异由 T21（Issue `#22`）交付，并行后台任务管理由 T16（Issue `#17`）交付，EmberProbe MCP 工具转发接入由 T19（Issue `#20`）交付。

## 复现命令

```bash
uv run --locked ruff check .
uv run --locked pytest -v tests/test_preprocessing_and_custom_analysis.py tests/test_script_submission_and_solidification.py
uv run --locked pytest
uv run --locked python scripts/smoke_install_and_doctor.py --output /tmp/t15-smoke.json
```
