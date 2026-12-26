# EmberProbe Lab v0.1 跨平台复核与首版证据汇总（T24 / Issue #25）

对应 Issue `#25`（验收 `A1–A14`；**本任务 PR 仅使用 `Refs #25`，不关闭 Issue**）。

> **发布门禁与真机声明**：**禁止标为已发布通过（`release_ready = false`，`all_criteria_passed = false`，`release_status = "release_blocked_unverified_hardware"`）**。本仓库已完成 v0.1 软件实现、无硬件契约/回环验证及 Linux + Windows 双平台普通 CI 安装、启动与固定录制离线重放核对，但**真实 MCU、普通传感器与教学台架实机验收覆盖平台数为 `0`（`hardware_platforms_covered = []`）**。模拟数据、开发副本回环与普通 CI 均**绝不等于真机实测**；本离线核对器仅作 A1–A14 软件汇总与未实机阻断，不接受纯文本声明开放发布，实机签收须另行通过独立实机资料包（`emberlab verify-raw` / `verify-online --require-hardware`）与人工台架复核完成。

## 1. 核对摘要与上游构建差异

| 项目 | 核对结果 |
| --- | --- |
| 软件与跨平台核对 | `software_verification_passed = true`、`cross_platform_passed = true`、`issues = []` |
| 首版发布签收门禁 | `release_ready = false`、`all_criteria_passed = false`、`release_status = "release_blocked_unverified_hardware"` |
| 普通 CI 覆盖平台 | `Linux` (`ubuntu-latest`)、`Windows` (`windows-latest`) |
| 真实硬件覆盖平台 | **无**（`0` 个平台完成实机验收） |
| 固化脱敏证据产物 | [t24-replay-linux-ci.json](./t24-replay-linux-ci.json)、[t24-replay-windows-ci.json](./t24-replay-windows-ci.json)、[t24-v0.1-evidence-bundle.json](./t24-v0.1-evidence-bundle.json) |
| 上游基线仓库与提交 | `BakeSheep/EmberProbe-MCU-Flash-Debug` @ `48c61bceabec9080f1e44303199e3cc0ba06beb1` |
| 上游开发构建与补丁 | `EmberProbe v0.9.7 beta` + [0001-t11-lab-independent-stream-subscription.patch](../../upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch) + [0002-t19-mcp-lab-compute-forwarding.patch](../../upstream/emberprobe-48c61bce-t19/0002-t19-mcp-lab-compute-forwarding.patch) |
| 与上游正式版差异 | 上游基线 `48c61bce` 及正式发布版均**不包含** T11 独立实时订阅路由（`lab.subscribe` / `lab.pull` / `lab.history.query` / `lab.unsubscribe`）及 T19 现有 MCP 计算转发工具（`lab_status` / `lab_start` / `lab_execute` / `lab_results` / `lab_interrupt` / `lab_restart` / `lab_stop`）；未向上游仓库提交 PR（`upstream_pr_submitted = false`）。 |
| 离线核对可信边界 | JSON 中的 `ci_run_url` 与 `git_commit_sha` 在本工具内执行格式与双平台一致性核对，权威 CI 执行证明以 GitHub Actions 页面为准；离线汇总核对器禁止通过改写 JSON 文字开放 `release_ready = true`。 |

## 2. 跨平台安装、启动与同一固定录制离线重放核对（Linux / Windows）

以下双平台脱敏证据取自 PR `#49` 代码提交 `d0237b97860496d7324aab24da4c2e600eade70e` 在 GitHub Actions 上实跑全绿的真实双平台运行记录（`push` 与 `pull_request` 全部 6 个作业全绿，无任何伪造或本地顶替）：

### 2.1 双平台 GitHub Actions 权威运行记录

| 触发事件 | 代码提交 SHA | Workflow Run | `test-and-smoke (ubuntu-latest)` | `test-and-smoke (windows-latest)` | `cross-platform-evidence-review` |
| --- | --- | --- | --- | --- | --- |
| `push` | `d0237b97860496d7324aab24da4c2e600eade70e` | [Run 51942601506](https://github.com/cmz488/emberprobe_lab/actions/runs/51942601506) | [SUCCESS (Job 160596326224)](https://github.com/cmz488/emberprobe_lab/actions/runs/51942601506/job/160596326224) | [SUCCESS (Job 160596325981)](https://github.com/cmz488/emberprobe_lab/actions/runs/51942601506/job/160596325981) | [SUCCESS (Job 160605067420)](https://github.com/cmz488/emberprobe_lab/actions/runs/51942601506/job/160605067420) |
| `pull_request` | `d0237b97860496d7324aab24da4c2e600eade70e` | [Run 51942608859](https://github.com/cmz488/emberprobe_lab/actions/runs/51942608859) | [SUCCESS (Job 160596349651)](https://github.com/cmz488/emberprobe_lab/actions/runs/51942608859/job/160596349651) | [SUCCESS (Job 160596350074)](https://github.com/cmz488/emberprobe_lab/actions/runs/51942608859/job/160596350074) | [SUCCESS (Job 160605561618)](https://github.com/cmz488/emberprobe_lab/actions/runs/51942608859/job/160605561618) |

### 2.2 双平台安装、诊断与后端启停对照（`Run 51942601506` 脱敏产物）

| 检查项 | Linux（`t24-replay-linux-ci.json`） | Windows（`t24-replay-windows-ci.json`） | 结论 |
| --- | --- | --- | --- |
| 操作系统与架构 | `Linux 7.0.0-1021-aws (x86_64)` | `Windows 2025Server (AMD64)` | 双平台真实独立执行 |
| Python / 包版本 / CLI | `3.12.16` / `0.1.0` / `emberlab 0.1.0` | `3.12.10` / `0.1.0` / `emberlab 0.1.0` | 主次版本与包版本一致 |
| 同一 Git 提交 SHA | `d0237b97860496d7324aab24da4c2e600eade70e` | `d0237b97860496d7324aab24da4c2e600eade70e` | 完全一致 |
| 来源与硬件红线 | `ci_github_actions` (`test-and-smoke (Linux)`)；`hardware_executed=false`、`hardware_verified=false`、`real_credentials_used=false` | `ci_github_actions` (`test-and-smoke (Windows)`)；`hardware_executed=false`、`hardware_verified=false`、`real_credentials_used=false` | 严格脱敏，零真实设备与凭据 |
| 未初始化诊断 (`doctor`) | `returncode=1`, `offline_ready=false` | `returncode=1`, `offline_ready=false` | 一致 |
| 工程初始化与诊断 (`init` -> `doctor`) | `init=0`, `doctor=0`, `offline_ready=true`, `online_ready=false` | `init=0`, `doctor=0`, `offline_ready=true`, `online_ready=false` | 一致 |
| 持久化后端启停 (`start` -> `status` -> `stop`) | `running` / `idle` / `gen=1` -> `stopped` | `running` / `idle` / `gen=1` -> `stopped` | 一致（无孤儿进程与句柄残留） |

### 2.3 三组固定录制完整 64 位规范 SHA-256、守卫与排名一致性

三组用例均在隔离临时工程内执行真实 CLI `submit` -> `stop` -> 删除 `.runtime` 缓存并删除原脚本与原输入副本 -> `replay` / `report export --with-replay` + `report verify`，并从实际 `replay_reference` / `offline_guard` 读取并断言 `replay_verdict="matched"`、`within_tolerance=true`、`code_executed=true`、`hardware_access_allowed=false`、`blocked_hardware_attempts=0` 与父目录文件 SHA-256 零变动：

| 用例 | 数据集 / 固件 | 主录制完整 64 位规范 SHA-256 | 辅助留出完整 64 位规范 SHA-256 | 固定脚本 SHA-256 | 双平台一致性 |
| --- | --- | --- | --- | --- | --- |
| `temperature_stats_replay` | `sample-thermal-recording-v1` / `stm32f4-thermal-demo@0.1.0` | `7fe7d191a8d4660ce018ffcd1e6b9819148f70d72c06f98fc094f5aec7c938b6` | — | `d74d21ef88b85850d6bfca423818d28ce4dbc2e525d9319b59eb6b7e9e961b58` | 仓库样本绑定、SHA、数值与守卫全部一致 |
| `mechanical_damping_report_replay` | `sample-mechanical-free-decay-v1` / `stm32f4-spring-mass-bench-sim@0.1.0` | `d1c15dd56e0690cada72a703dbf10dce770ed07c4b37f5a461756b3bb9e12f49` | — | `597c21e573fb08eb8fd0be0883ccbf9a3614dd7eee3455e80bad195834f7a914` | 仓库样本绑定、SHA、离线报告复核、数值与守卫全部一致 |
| `thermal_pid_report_replay` | `sample-thermal-step-fit-v1` / `stm32f4-thermal-block-sim@0.1.0` | `6368c596a89516d62a680121a617276a30e4f8297f6effdf8c47b26672b628a2` | `9d0b22c140c95533fc92fda5401f39b05f6a85e72fac5afa32f44fcaa2f620fc` | `82d90e36c104b3b5791b41fc19d8132755c46b49b41a4e79a5be3c622c7555fd` | 仓库样本绑定、双 SHA、11 项 PID 候选排名与数值全部一致 |

- **`thermal_pid_report_replay` 双平台一致候选表顺序**（`ranking_verified = true`）：`["baseline", "cand-010", "cand-002", "cand-008", "cand-006", "cand-009", "cand-005", "cand-003", "cand-001", "cand-004", "cand-007"]`。

### 2.4 双平台全量 23 项数值指标比对明细（预登记容差 `abs_tol = 1e-9`、`rel_tol = 1e-6`）

| 用例 | 指标 | Linux 实测值 | Windows 实测值 | 绝对差 | 容差内 |
| --- | --- | ---: | ---: | ---: | --- |
| `temperature_stats_replay` | `moving_avg_last_c` | `28` | `28` | `0.000e+00` | 是 |
| `temperature_stats_replay` | `temperature_max_c` | `30` | `30` | `0.000e+00` | 是 |
| `temperature_stats_replay` | `temperature_mean_c` | `25` | `25` | `0.000e+00` | 是 |
| `temperature_stats_replay` | `temperature_min_c` | `20` | `20` | `0.000e+00` | 是 |
| `temperature_stats_replay` | `temperature_std_c` | `3.74165738677` | `3.74165738677` | `0.000e+00` | 是 |
| `temperature_stats_replay` | `temperature_valid_count` | `6` | `6` | `0.000e+00` | 是 |
| `temperature_stats_replay` | `voltage_invalid_count` | `1` | `1` | `0.000e+00` | 是 |
| `temperature_stats_replay` | `voltage_mean_v` | `3.3` | `3.3` | `0.000e+00` | 是 |
| `temperature_stats_replay` | `voltage_missing_count` | `1` | `1` | `0.000e+00` | 是 |
| `temperature_stats_replay` | `voltage_valid_count` | `4` | `4` | `0.000e+00` | 是 |
| `mechanical_damping_report_replay` | `damped_freq_hz` | `2.14616116478` | `2.14616116478` | `0.000e+00` | 是 |
| `mechanical_damping_report_replay` | `damping_ratio` | `0.0468918642465` | `0.0468918642465` | `0.000e+00` | 是 |
| `mechanical_damping_report_replay` | `fit_rmse` | `0.640975302149` | `0.640975302149` | `0.000e+00` | 是 |
| `mechanical_damping_report_replay` | `natural_freq_hz` | `2.14852460307` | `2.14852460307` | `0.000e+00` | 是 |
| `mechanical_damping_report_replay` | `ready_for_tuning` | `0` | `0` | `0.000e+00` | 是 |
| `thermal_pid_report_replay` | `baseline_iae` | `438.184246676` | `438.184246676` | `0.000e+00` | 是 |
| `thermal_pid_report_replay` | `best_candidate_iae` | `18.860462008` | `18.860462008` | `0.000e+00` | 是 |
| `thermal_pid_report_replay` | `candidate_count` | `11` | `11` | `0.000e+00` | 是 |
| `thermal_pid_report_replay` | `holdout_bias` | `0.0235470670011` | `0.0235470670011` | `0.000e+00` | 是 |
| `thermal_pid_report_replay` | `holdout_r2` | `0.99980466629` | `0.99980466629` | `0.000e+00` | 是 |
| `thermal_pid_report_replay` | `holdout_rmse` | `0.0950342534028` | `0.0950342534028` | `0.000e+00` | 是 |
| `thermal_pid_report_replay` | `model_gain` | `0.800442790776` | `0.800442790776` | `0.000e+00` | 是 |
| `thermal_pid_report_replay` | `model_tau` | `2.20348047173` | `2.20348047173` | `0.000e+00` | 是 |

## 3. A1–A14 逐项验收核对总表（严格区分普通 CI 与实机覆盖）

| 编号 | 验收项 | 关联票据 | 普通 CI / 软件 | 需实机 | 实机状态 | 实机覆盖平台 | 硬件 / 固件 / 上游构建 | 兼容性差异 | 未验证缺口 | 证据引用 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **A1** | 实机接入 | T01, T10, T11, T12, T13 | `passed` | 是 | `unverified` | 无 | 未实机覆盖（无真实 MCU、普通传感器与实机探针；仅开发副本回环） / 合成回环固件夹具 / `48c61bce (v0.9.7 beta) + 0001-t11` | 正式版无 `lab.*` 独立订阅接口，缺能力时显式降级离线；开发副本回环在 Linux 本地验证 | 真实 MCU + 普通传感器在真实 VS Code + 兼容 EmberProbe 下的连续采样接入与图表布局不变实机验收 | [t01](t01-cross-platform-smoke.md)、[t11](t11-upstream-subscription.md)、[t13](t13-raw-sample-verification.md) |
| **A2** | 原始数据 | T02, T03, T10, T12, T13 | `passed` | 是 | `unverified` | 无 | 未实机覆盖（无真实 MCU 与上游实机导出 CSV 归档） / 合成回环样本与内置教学录制 / `48c61bce + 0001-t11` | `variables.exportCsv` 覆盖图表监视通道；非图表隐藏通道仅支持同源辅助对照，不可单独通过独立 A2 | 真实 MCU 连续采样下冻结共同区间与上游独立原始 CSV 归档的逐点零未解释丢样核对 | [t13](t13-raw-sample-verification.md)、[raw-sample-verification.md](../design/raw-sample-verification.md) |
| **A3** | 在线计算 | T16, T19, T20, T23 | `passed` | 是 | `unverified` | 无 | 未实机覆盖（无真实 MCU、VS Code 宿主与外部 Agent UI 会话） / `t23_bench_synthetic.elf@555555555555` / `48c61bce + 0001-t11 + 0002-t19` | 上游正式版不含 T19 7 个 MCP 计算转发工具，未安装 Lab 时返回 `LAB_NOT_INSTALLED` 且上游可用 | 真实 MCU 采样结束前经真实 VS Code EmberProbe MCP 与外部 Agent UI 观察至少 2 个不同窗口更新（含前台忙、关面板、退对话） | [t16](t16-parallel-background-tasks.md)、[t19](t19-mcp-compute-submission.md)、[t20](t20-analysis-skill-takeover.md)、[t23](t23-online-analysis-and-benchmark.md) |
| **A4** | 人工接管 | T14, T15, T16, T19, T20 | `passed` | 是 | `unverified` | 无 | 未实机覆盖（无真实硬件在线采样会话跨宿主接管） / 离线录制与本地回环会话 / `48c61bce + 0001-t11 + 0002-t19` | Linux 后台暂停为 `SIGSTOP/SIGCONT` 抢占式，Windows 为检查点协作式；Windows 前台中断经内核回环令牌通道；T18 通用任务仅在线可查 | 真实 MCU 在线采样场景下外部 AI 退出后由人工无 AI 接管真实硬件会话并持续导出 | [t14](t14-persistent-kernel.md)、[t15](t15-script-submission-and-solidification.md)、[t16](t16-parallel-background-tasks.md)、[t20](t20-analysis-skill-takeover.md) |
| **A5** | 故障处理 | T10, T11, T17, T23 | `passed` | 是 | `unverified` | 无 | 未实机覆盖（无真实探针物理断连、重刷固件与三态真机台架） / 合成回环会话与 ELF 切换夹具 / `48c61bce + 0001-t11 + 0002-t19` | 三态性能阈值保持 `deferred_until_real_hardware_baseline`；跨未校准时钟域端到端延迟统一置 `null` | 真实探针物理断连、重刷固件、慢消费者真实积压与 Lab 退出时的上游零阻塞及三态真机性能基线实测 | [t17](t17-backlog-gap-session-switch.md)、[t23](t23-online-analysis-and-benchmark.md) |
| **A6** | 基础计算 | T02, T15, T22 | `passed` | 否 | `not_required` | 无 | 参考数据与预登记容差验证（不要求独立实机；实测对象归 A10/A11） / 内置教学录制样例 / 离线核心不依赖上游补丁 | Linux 与 Windows 双平台 NumPy/SciPy 数值误差为 `0.0`（远优于 `1e-9 / 1e-6`） | 无 | [t15](t15-script-submission-and-solidification.md)、[t22](t22-report-replay-verification.md) |
| **A7** | 重放 | T15, T21, T22 | `passed` | 是 | `unverified` | 无 | 未实机覆盖（已完成离线录制停机清缓存重放，尚无实机运行记录重放） / 内置教学录制样例 / 离线核心不依赖上游补丁 | 离线重放子进程通过闭包固化 PEP 578 审计钩子阻断 Python 层网络与硬件访问，但不等同 OS 级容器强沙箱；Windows 路径已归一化 | 保存真实 MCU 在线实测运行记录，断开真实硬件并重启后端后的 A7 实机离线重放验收 | [t21](t21-offline-replay.md)、[t22](t22-report-replay-verification.md)、[t24-v0.1-evidence-bundle.json](t24-v0.1-evidence-bundle.json) |
| **A8** | 隔离 | T18 | `passed` | 否 | `not_required` | 无 | 双隔离临时工程多进程软件验证（未触及真实设备与真实 EmberProbe 凭据） / 不涉及真实固件 / 离线核心不依赖上游补丁 | Linux 用 `RLIMIT_AS/RLIMIT_CPU + PR_SET_PDEATHSIG + SIGSTOP`；Windows 用 Win32 Job Object + 协作检查点暂停；不含 OS 容器强沙箱或磁盘总配额 | 真实 VS Code + EmberProbe 多工作区真实凭据联调与 OS 级容器强沙箱（不在 v0.1 进程隔离范围内） | [t18](t18-execution-isolation.md)、[t18-isolation-verification.json](t18-isolation-verification.json) |
| **A9** | 跨平台 | T01, T21, T24 | `passed` | 是 | `unverified` | 无 | 普通 CI 双平台（Linux + Windows）安装、启动与三组固定录制重放全绿；实机覆盖平台数=0 / 仓库 3 组固定录制 / `48c61bce + 0001-t11 + 0002-t19` | 已实证 Linux 与 Windows 同一固定录制 64 位 SHA-256、脚本 SHA-256、23 项数值指标与 11 项 PID 排名一致；普通 CI 不等同任一平台真机实测 | Linux 或 Windows 至少一个真实桌面宿主 + 真实 MCU 台架的实机端到端覆盖（未实测平台严禁标为实机通过） | [ci.yml](../../.github/workflows/ci.yml)、[t24-replay-linux-ci.json](t24-replay-linux-ci.json)、[t24-replay-windows-ci.json](t24-replay-windows-ci.json) |
| **A10** | 实测辨识 | T03, T04, T22 | `passed` | 是 | `unverified` | 无 | 未实机覆盖（无真实普通教学对象输入输出实测记录） / `recorded_thermal_step_fit.json` / 离线核心不依赖上游补丁 | 模拟录制显式标注 `evidence_origin=simulated_recording`，报告校验器拒绝将其伪装为真机实测 | 真实普通教学对象（如热过程/电机台架）输入输出实测记录的一阶模型辨识与单位核验 | [t22](t22-report-replay-verification.md)、[test_first_order_identification.py](../../tests/test_first_order_identification.py) |
| **A11** | 阻尼分析 | T05, T22 | `passed` | 是 | `unverified` | 无 | 未实机覆盖（已知真值与内置机械仿真衰减通过，缺真实机械教学台衰减采样） / `recorded_mechanical_free_decay.json` / 离线核心不依赖上游补丁 | 缺少校准质量与运动坐标约束时强制拒绝推算有量纲物理阻尼系数，且禁止自由衰减结果进入 PID 整定 | 真实机械教学台架自由衰减实测记录的阻尼比与固有频率核查 | [t22](t22-report-replay-verification.md)、[test_damping_estimation.py](../../tests/test_damping_estimation.py) |
| **A12** | 独立验证 | T06, T22 | `passed` | 是 | `unverified` | 无 | 未实机覆盖（内置热过程留出仿真记录验证通过，缺真实对象留出实测数据） / `recorded_thermal_step_holdout.json` / 离线核心不依赖上游补丁 | 区间泄漏、同源重叠、验证失败与证据不足均硬阻断进入 PID 整定 | 至少一个真实受控教学对象模型在独立实测留出记录上通过预登记误差阈值验证 | [t22](t22-report-replay-verification.md)、[test_model_validation.py](../../tests/test_model_validation.py) |
| **A13** | 整定与复现 | T07, T08, T22 | `passed` | 是 | `unverified` | 无 | 未实机覆盖（已基于内置仿真模型完成候选整定、仿真对照与双平台离线重放，零设备写入） / 仿真模型对照与离线重放（禁止自动应用 PID 参数到 MCU） / 离线核心不依赖上游补丁 | Linux 与 Windows 双平台复算候选指标与 11 项排名完全一致，且强制 `hardware_accessed=false` | 基于通过 A12 实机独立验证的真实对象模型生成候选、离线重放并在人工确认边界下评估台架表现 | [t22](t22-report-replay-verification.md)、[t22-report-replay-verification.json](t22-report-replay-verification.json) |
| **A14** | 主动采集设计 | T09 | `passed` | 否 | `unverified` | 无 | 仅完成方法设计、双层限幅规范、报告契约、Skill 与 17/17 虚构事件桌面预演（零硬件调用） / 虚构固件安全契约预演 / 实机边读边写须复用上游 `variables_write` 并经人工确认 | 按 v0.1 规格仅交付无硬件设计评审与桌面预演；未经人工确认与实机台架验证严禁标为已实机通过 | 现场人员单次人工确认及真实教学台架上的 MCU 硬限幅、斜率限幅、联锁禁用锁存与超时回退实机验证 | [method.md](../design/emberprobe-active-capture/method.md)、[SKILL.md](../design/emberprobe-active-capture/SKILL.md)、[t09](t09-active-capture-rehearsal.md) |

## 4. 明确列出的未验证证据（Issue #25 与 #1 保持 Open）

1. **[A1 实机接入]**：真实 MCU + 普通传感器在真实 VS Code + 兼容 EmberProbe 下的连续采样接入与图表布局不变实机验收。
2. **[A2 原始数据]**：真实 MCU 连续采样下冻结共同区间与上游独立原始 CSV 归档的逐点零未解释丢样核对。
3. **[A3 在线计算]**：真实 MCU 采样结束前经真实 VS Code EmberProbe MCP 与外部 Agent UI 观察至少 2 个不同窗口更新（含前台忙、关面板与退对话）。
4. **[A4 人工接管]**：真实 MCU 在线采样场景下外部 AI 退出后由人工无 AI 接管真实硬件会话并持续导出。
5. **[A5 故障处理]**：真实探针物理断连、重刷固件、慢消费者真实积压与 Lab 退出时的上游零阻塞及三态真机性能基线实测。
6. **[A7 重放]**：保存真实 MCU 在线实测运行记录，断开真实硬件并重启后端后的 A7 实机离线重放验收。
7. **[A9 跨平台]**：Linux 或 Windows 至少一个真实桌面宿主 + 真实 MCU 台架的实机端到端覆盖（未实测平台严禁标为实机通过）。
8. **[A10 实测辨识]**：真实普通教学对象（如热过程/电机台架）输入输出实测记录的一阶模型辨识与单位核验。
9. **[A11 阻尼分析]**：真实机械教学台架自由衰减实测记录的阻尼比与固有频率核查。
10. **[A12 独立验证]**：至少一个真实受控教学对象模型在独立实测留出记录上通过预登记误差阈值验证。
11. **[A13 整定与复现]**：基于通过 A12 实机独立验证的真实对象模型生成候选、离线重放并在人工确认边界下评估台架表现。
12. **[A14 主动采集设计]**：现场人员单次人工确认及真实教学台架上的 MCU 硬限幅、斜率限幅、联锁禁用锁存与超时回退实机验证。

## 5. 防伪造与回归验证结果

- **代码与扁平度**：`uv run --locked ruff check .` 全部通过（0 错误）；全部新增/修改文件 AST 控制流嵌套深度 `<= 2`。
- **离线门禁与负例自检**：`scripts/verify_release_evidence_t24.py` 内建 10 组防伪造与一致性负例全部 `10/10` 精准拒收（含逼真硬件文字伪造 `release_ready=true`、伪造 A1 实机状态、同平台伪装、假仓库样本 SHA、跨平台提交 SHA/CI Run URL 失配、数值漂移、缺 A14 与敏感路径泄漏）。
- **只读 CLI 发布门禁**：
  - `uv run --locked emberlab verify-release docs/evidence/t24-v0.1-evidence-bundle.json --json` -> 退出码 `0`（`software_verification_passed=true`、`cross_platform_passed=true`、`release_ready=false`、`release_status="release_blocked_unverified_hardware"`、`issues=[]`）。
  - `uv run --locked emberlab verify-release docs/evidence/t24-v0.1-evidence-bundle.json --require-release-ready --json` -> 退出码 `1`（强制阻断未实机通过时标为已发布）。
- **T24 专项测试套件**：`tests/test_release_evidence_t24.py` 全部 `31 passed, 0 skipped`（包含仓库已固化双平台汇总包的一致性与发布门禁实测、真实 CLI 跨平台固定录制重放与 Windows 临时目录句柄重试清理测试）。

## 6. 复现命令

```bash
uv run --locked ruff check .
uv run --locked pytest -v tests/test_release_evidence_t24.py
uv run --locked python scripts/verify_cross_platform_t24.py --output /tmp/t24-replay-local.json
uv run --locked emberlab verify-release docs/evidence/t24-v0.1-evidence-bundle.json --json
# 启用发布门禁（预期返回退出码 1 且 release_status=release_blocked_unverified_hardware）
uv run --locked emberlab verify-release docs/evidence/t24-v0.1-evidence-bundle.json --require-release-ready --json
```
