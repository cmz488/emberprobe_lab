# v0.1 T22 辨识与整定报告生成及离线重放验证记录

对应 Issue `#23`（验收 `A6`、`A7`、`A11`、`A13`：基于已合并的 T04 一阶辨识、T05 自由衰减阻尼估计、T06 独立留出验证、T07 PID 基线仿真、T08 自动 PID 候选整定及 T15/T21 持久化固化与离线重放接口，独立提供阻尼分析报告和一阶模型 PID 参数整定对照报告；区分实测、拟合、留出预测与控制仿真四类证据层级，保留输入、假设、质量、失败原因、候选表、静态图与可复算清单，支持 CLI 导出与离线重放复核指标与排序，并在证据不足时明确补测需求）。

> **范围与真机声明**：本票全部本地与 CI 验证均在 `/tmp` 隔离测试工程内执行：`hardware_executed = false`、`real_credentials_used = false`、`isolated_temp_projects_only = true`。未操作任何真实 MCU 设备、未使用真实凭据、未修改其他工程或现有用户服务。**模拟数据、内置教学录制样例、控制仿真与离线回放均不等同于真实硬件实测。**

## 1. 本地验证环境与基线

- 合并基线：`origin/main`（`c372618`，已包含 T01–T23 全部能力，完整保留 T20 `inspect-vars`/`export`、T21 `replay` 与 T23 `verify-online` 接口）
- 本地环境：`Linux-7.3.9-arch1-1-x86_64-with-glibc2.44` / Python `3.12.12` / `uv` 锁定环境（`pyproject.toml` 与 `uv.lock` 零新增依赖）
- 核心实现模块：
  - [src/emberlab/report_models.py](../../src/emberlab/report_models.py)（报告数据结构、证据来源分级、防模拟伪装校验、保值规范化可重放映射与补测需求模型）
  - [src/emberlab/report_plots.py](../../src/emberlab/report_plots.py)（Matplotlib Agg 无 GUI 静态图生成，按需懒导入并将 `MPLCONFIGDIR` 定向至系统临时目录，零 HOME 目录污染）
  - [src/emberlab/report_render.py](../../src/emberlab/report_render.py)（独立阻尼报告、一阶模型 PID 对照报告及离线复核结果中文 Markdown 渲染）
  - [src/emberlab/report_verify.py](../../src/emberlab/report_verify.py) 与 [src/emberlab/_report_verify_checks.py](../../src/emberlab/_report_verify_checks.py)（零硬件离线指标/曲线复算、调用公开 `evaluate_free_decay` / `evaluate_physical_damping` / `simulate_first_order_zoh` / `resolve_pid_time_grid` / `resimulate_pid_closed_loop` / `evaluate_pid_response` / `rank_pid_candidates` 复核时间网格、设定值、闭环轨迹、候选排序、配置快照与同链路溯源一致性、静态图 SHA-256 核验及 T21 `run_store`/`replay` 父子重放对照）
  - [src/emberlab/reports.py](../../src/emberlab/reports.py)（独立阻尼与一阶 PID 报告构建、固化记录助手 `record_report_in_run`、报告包导出及 T21 联动导出）
  - [src/emberlab/cli.py](../../src/emberlab/cli.py)（新增 `emberlab report export` 与 `emberlab report verify` 子命令）
- 自动化测试入口：[tests/test_reports_and_replay.py](../../tests/test_reports_and_replay.py)（17 项单元与真实独立子进程 CLI 集成测试，覆盖第一至七轮离线复核防篡改、旧版重放单源一致与边界反例）
- 独立验证脚本：[scripts/verify_reports_t22.py](../../scripts/verify_reports_t22.py)
- 脱敏结构化证据：[docs/evidence/t22-report-replay-verification.json](./t22-report-replay-verification.json)

## 2. 验收项软件实测覆盖摘要（Issue #23 / 软件侧 A6、A7、A11、A13）

| 验收维度 | 实现与验证点 | 本地实测结果（隔离工程） |
| --- | --- | --- |
| 独立阻尼分析报告（A6 / A11） | 基于 T05 `DampingEstimationResult`（及可选 T06 自由衰减留出验证）生成独立 `DampingReport`；强制 `ready_for_tuning = false` 禁止直接进入 PID 整定；区分 `measured`/`fitted`/`holdout_prediction` 层；输出无量纲阻尼比、阻尼振荡频率、固有频率、不确定性、区间敏感性与静态图；缺少校准物理约束时显式拒绝推算有量纲阻尼系数并列出补测需求；闭环/不可辨识失败路径保留原因、静态图与补测项 | 通过：正常估计、带校准物理约束+留出验证、闭环不可辨识失败路径全部覆盖，离线调用公开 `evaluate_free_decay` / `evaluate_physical_damping` 复算拟合/留出曲线、误差与物理阻尼系数全绿 |
| 独立一阶模型 PID 对照报告（A6 / A12 / A13） | 基于 T04 一阶辨识、T06 独立留出验证与 T07/T08 PID 基线/自动候选整定生成独立 `FirstOrderPIDReport`；严格校验同链路 `identification_id`/`model_validation_id`/`model`；区分 `measured`/`fitted`/`holdout_prediction`/`control_simulation` 四层证据；完整输出候选对照表（参数与单位、可行性、排名、超调、调节时间及未稳定原因、稳态误差、IAE、峰值控制量、饱和占比、目标值、基线差值、违约明细与淘汰/改进说明）及 2 张静态图；保留常值不可辨识、缺少留出验证、区间重叠泄漏、无可行候选、仅基线仿真等全部失败/阻断路径 | 通过：全链路导出、失败/阻断/无可行/仅基线路径全覆盖，离线调用公开 `simulate_first_order_zoh`、`resolve_pid_time_grid`、`resimulate_pid_closed_loop`、`evaluate_pid_response`、`rank_pid_candidates` 独立复算时间网格、设定值、闭环轨迹、五项指标、归一化尺度、候选表全字段与候选排名顺序全绿 |
| 反伪装与离线自洽核验边界（禁止模拟伪装为实测） | 全报告显式栈递归扫描仿真/内置样例/夹具特征；拒绝未知 `evidence_origin`、拒绝 `evidence_origin` 与 `hardware_measured` 矛盾、拒绝将仿真/样例数据伪装为真机实测或降级标为 `recorded_unverified_hardware`；声明真机实测强制要求非空 `hardware_evidence_ref`；双向精确核验 `evidence_layers_present` 与实际数据块严格一致、`layer_descriptions` 键集与描述文本、`simulation_not_equal_measurement_notice` 防误导声明；调用 `report_models` 单一真源精确集合比对 `unverified_evidence`（零多余/缺失/重复条目，阻断额外误导声明）与 `retest_requirements`（逐项比对 `code`/`priority`/`category`/`reason`/`suggested_action`，零缺项/多余/重复/文本改写），并在非真机/缺证据/失败阻断状态下禁止返回 `verdict="verified"`；离线复核校验 `identifiable`/`model` 自洽、`holdout_validation` 必填及可选阈值类型范围/`threshold_checks` 精确集合与逐项 `observed`/`threshold`/`passed`/`overlap` 必需字段且从实际 `timestamps` 数组、实测重合序列、主拟合块及顶层 `input_summary`/`quality_summary`/`reproducibility` 交叉核验同源、重叠与 `overlap_interval` 交集数值（含无 `metrics` 阻断态）/`dynamic_evidence` 动态标准差复算、同链路 ID 与模型一致、PID 时间网格与 `setpoint`/轨迹重算、完整整定与仅基线路径候选表全字段（含 `generation_stage` 合法枚举与 `evaluation_order` 连续唯一序列及 `cand-NNN` 一致）、`reproducibility.config_snapshot` 交叉核验、`resolved_objective_scales` 独立复算及静态图 SHA-256 校验；导出路径禁止 `.runtime`、不可变固化运行目录内部及路径穿越；`--from-json` 拒绝与 `--with-replay`/`--replay-run-id` 混用 | 通过：第一轮 9 项、第二轮 5 类、第三轮 5 组、第四轮 4 组、第五轮 3 组与第六轮 4 组离线复核对抗反例、路径穿越拦截、无图导出拒检与参数冲突拒绝全部拦截通过 |
| CLI 导出与 T21 离线重放闭环（A7 / A11 / A13） | 新增 `emberlab report export` 与 `emberlab report verify` 子命令；复用 `run_store.get_run_record`、`replay.replay_run`、`replay.inspect_replay_materials`、`replay.compare_run_records` 零重复实现；多输入场景（拟合 + 独立留出）将留出录制另行固化为独立只读 T15 运行记录后，停机清空 `.runtime` 并删除原始脚本、原始拟合与原始留出文件仍可离线重放通过，父运行目录全部文件 SHA-256 零变动；缺失持久化材料时返回 `replay_failed` 并列明 `replay_missing_materials` 补测需求 | 通过：双报告 CLI 停机清缓存删全量源文件重放 `verdict = "matched"`、父运行 SHA-256 零变动、缺失材料阻断列缺与未授权工程 `PROJECT_NOT_AUTHORIZED` 拒绝全绿 |

> **信任边界说明**：单份离线报告 JSON 的复核（含 `reproducibility.config_snapshot` 与 `input_summary`/`quality_summary`/`input_refs` 交叉核对）用于证明报告内部证据层、轨迹、指标、候选表、配置快照、留出溯源与门禁的自洽性，但在无外部预登记锚点时无法抵抗“将配置块、配置快照、候选表与尺度同步自洽重写”或“在非完全重合数组上同步自洽改写全部留出侧溯源字段（含 `holdout_validation`、`input_summary`、`quality_summary` 与 `reproducibility`）以消除同源标记”的离线伪造；因此单文件离线复核**不替代** T21 固化运行的 `integrity.json` 完整性清单校验与外部预登记锚点。

> **多输入固化边界说明**：单次 T15 固化运行仅自动保存其主 `input_path` 副本；当分析脚本同时依赖拟合段与独立留出段两份数据时，须将留出录制另行固化为独立只读运行（通过 `run_store.get_run_record` 引用其不可变 `input/recording.json`）或工程内不可变资产，否则删除外部留出文件后离线重放将因缺少留出输入而失败并记录异常。

## 3. 本地质量检查结果

- `uv run --locked ruff check .`：全部通过；
- 新增与修改文件控制流嵌套深度 AST 核查：全部 `<= 2`（零违规）；
- `uv run --locked python scripts/verify_reports_t22.py --output docs/evidence/t22-report-replay-verification.json`：通过（`passed = true`、`hardware_executed = false`、`hardware_accessed = false`、`parent_runs_sha256_unchanged = true`、`anti_spoofing_blocked = true`）；
- `uv run --locked pytest -v tests/test_reports_and_replay.py`：`17 passed`（覆盖阻尼与一阶 PID 两套报告、第一至七轮离线复核防篡改与旧版无 `integrity.json` 重放单源一致回归、双固化留出输入删源文件 T21 重放闭环）；
- `uv run --locked pytest -v tests/test_background_tasks.py -k test_inflight_pause_and_stop_freeze_results_without_fake_failure`：连续 3 次 `1 passed`（Windows 在途暂停独立小修）；
- `uv run --locked pytest -q tests/test_online_verification.py tests/test_cli.py`：`40 passed, 1 skipped`（确认合入 `origin/main` T23 `verify-online` 及 CLI 零回归）；
- `uv run --locked pytest -q tests/test_analysis_skill_takeover.py tests/test_cli.py tests/test_damping_estimation.py tests/test_pid_baseline.py tests/test_pid_tuning.py`：`49 passed, 1 skipped`；`tests/test_execution_isolation.py tests/test_persistent_kernel_cli.py`：`17 passed`（确认 T20 接管导出路径及 T05/T07/T08/T14/T18/CLI 行为零回归）；
- 全量跨平台回归测试结果以第 5 节 GitHub Actions `ubuntu-latest` 与 `windows-latest` CI 为准。

## 4. 明确列出的未验证证据（模拟不等于实测）

以下项目尚未在本次交付中实测，不以软件隔离测试、内置教学录制、控制仿真或离线回放替代：

1. **真实机械教学台与真实 MCU 自由衰减实测（A11 真机部分）**：当前阻尼报告与离线重放基于内置仿真录制样例（`evidence_origin = "simulated_recording"`）与解析夹具验证，尚无真实机械台架实机采样记录。
2. **真实受控教学对象实机辨识、留出验证与人工确认后的 PID 闭环台架验证（A10 / A12 / A13 真机部分）**：当前一阶模型与 PID 候选对照基于内置热过程仿真录制与闭环控制仿真（`hardware_written = false`），推荐参数尚未在真实 MCU 硬件闭环验证。
3. **真实硬件实测运行的断开设备离线重放（A7 真机部分）**：尚未使用真实 MCU 实机在线采样生成的原始运行记录完成真机断开重放验收。

## 5. 跨平台 CI 验证记录

- PR `#47`（`https://github.com/cmz488/emberprobe_lab/pull/47`，分支 `cmz488/v0.1-t22`）已通过双平台 GitHub Actions 全量实测回归：
  - Run `51932043249`（提交 `5b1cf55598d9c70847ceb6ce9295bc98a60c460f`，`https://github.com/cmz488/emberprobe_lab/actions/runs/51932043249`）：
    - `test-and-smoke (ubuntu-latest)`：成功，`383 passed, 6 skipped`（`14m30s`，`https://github.com/cmz488/emberprobe_lab/actions/runs/51932043249/job/160563036487`）；
    - `test-and-smoke (windows-latest)`：成功，`383 passed, 6 skipped`（`16m57s`，`https://github.com/cmz488/emberprobe_lab/actions/runs/51932043249/job/160563036658`）。
  - 合并最新 `origin/main`（`c372618`，含 T23 `verify-online`）及第六轮离线复核加固后的最终 HEAD 将以同一提交直接触发 PR `#47` 双平台 CI 与最终复审（见 PR `#47` Checks 页实时状态，不额外引入仅回填当轮链接的滚动文档提交）。

## 6. 复现命令

```bash
uv run --locked ruff check .
uv run --locked pytest -v tests/test_reports_and_replay.py
uv run --locked pytest
uv run --locked python scripts/smoke_install_and_doctor.py --output /tmp/t22-smoke.json
uv run --locked python scripts/verify_reports_t22.py --output /tmp/t22-verify.json
```
