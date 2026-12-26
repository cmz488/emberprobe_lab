# v0.1 T21 断开设备后离线重放运行验证记录

对应 Issue `#22`（验收 `A7`、`A9`：在 T15 固化运行快照之上，结合 T18 工程权限与执行隔离边界，实现后端停机并清空临时缓存、脱离设备后从持久副本离线创建新运行；不覆盖旧记录、保留父子标识、按预登记容差判定并输出差异报告，处理缺项、篡改、取消、超时、失败与无权限，在独立离线重放子进程内执行且禁止硬件/Bridge 调用）。

> **范围与真机声明**：本票全部本地与 CI 验证均在 `/tmp` 隔离测试工程内通过真实独立子进程执行：`hardware_executed = false`、`real_credentials_used = false`、`isolated_temp_projects_only = true`。未操作任何真实 MCU 设备、未使用真实凭据、未修改其他工程或现有用户服务。**软件测试、内置录制样例与隔离回放不等同于真实硬件 A7 实测。**

## 1. 本地验证环境与基线

- 合并基线：`origin/main`（`9250d3f`，已包含 T15 / T16 / T17 / T18 / T19）
- 本地环境：`Linux-7.3.9-arch1-1-x86_64-with-glibc2.44` / Python `3.12.12` / `uv` 锁定环境（`pyproject.toml` 与 `uv.lock` 零新增依赖）
- 自动化测试入口：[tests/test_offline_replay.py](../../tests/test_offline_replay.py)（14 项真实独立子进程 CLI 与 SDK 集成/单元测试）
- 独立验证脚本：[scripts/verify_replay_t21.py](../../scripts/verify_replay_t21.py)
- 脱敏结构化证据：[docs/evidence/t21-replay-verification.json](./t21-replay-verification.json)
- 本地全量验证结果（合并 `origin/main` `9250d3f` 并完成全部复审加固后实测）：
  - `uv run --locked ruff check .`：全部通过；
  - 新增与修改文件控制流嵌套深度 AST 核查：全部 `<= 2`；
  - `uv run --locked pytest -q`：全量 `365 passed, 5 skipped`（未配置本地上游 T19 开发副本环境变量时与 CI 跳过条件一致，含 T21 14 项测试、T16 并行后台任务测试及 T01–T19 全部既有测试）；
  - `uv run --locked python scripts/smoke_install_and_doctor.py --output /tmp/t21-smoke.json`：通过（`passed = true`）；
  - `uv run --locked python scripts/verify_replay_t21.py --output docs/evidence/t21-replay-verification.json`：通过（`passed = true`）。

## 2. 验收项软件实测覆盖摘要（Issue #22 / 软件侧 A7 & A9）

| 验收维度 | 实现与验证点 | 本地实测结果（隔离工程） |
| --- | --- | --- |
| 停机清缓存与脱离原始路径离线重放 | `emberlab init` -> `start` -> `submit`（固化代码、配置、`lab.toml`/`channels.toml`/`experiment.toml`、`dependencies.json`/`uv.lock`、`recording.json`/`data.parquet`/`input_manifest.json`、`integrity.json`、日志与静态图）-> `stop` -> 彻底删除 `.runtime` -> 删除原始脚本与原始录制文件、修改工作区 `channels.toml` -> `emberlab replay <ws> <run_id> --require-input --json` | 通过：`verdict = "matched"`、`within_tolerance = true`、`code_executed = true`，独立子进程执行不依赖原脚本/原输入或内存对象 |
| 独立进程上下文隔离 | 离线重放由独立子进程 `emberlab._replay_worker` 执行，不共享前台持久化 Kernel 的 `user_ns`、`sys.modules`、`os.environ` 与已建 HTTP 客户端 | 通过：前台修改 `math.floor` / `front_secret` / `_el_json` / `_el_rt` 不影响重放结果；重放内修改 `os.environ` 与 `math.floor` 不污染前台及后续提交 |
| 父子标识、不可变旧记录、非有限值与容差比对 | 新运行分配新 `run_id` 并记录 `parent_run_id`；重放前后父目录全部文件 SHA-256 逐字节零变动；支持全局 `--abs-tol`/`--rel-tol` 与 `--tolerance` 单字段覆盖，输出数据区间、配置、版本、数值与图表差异；`inf`/`-inf`/`nan` 明确标记 `non_finite_value` 禁止静默 `matched`；默认路径解析并按容差比对 `stdout` 数值（超容差或非数值文本漂移判 `tolerance_exceeded`） | 通过：父目录全部文件 SHA-256 零变动；容差内通过、超容差拒判、非有限值拒判与默认 `stdout` 数值漂移检测均通过 |
| 缺项列明、防篡改阻断与旧运行完整性边界 | 删除持久化 `recording.json`/`data.parquet`/`code.py`/`config.json`/`uv.lock` 或无输入加 `--require-input` 返回 `missing_materials` 且不以当前目录数据顶替；篡改代码、输入 JSON/Parquet/Manifest、`results.json`、`metadata.json`、删除 `integrity.json` 或将 `artifacts.integrity_file` 指向绝对路径/`..`/越界文件均返回 `tampered` 且 `code_executed = false`；缺少 `integrity.json` 的旧版 T15 运行明确标记 `integrity_manifest_present = false` 并输出结构化告警（`--require-integrity` 可强制拒放）；`failed` 复现失败证据、`interrupted`/`timeout` 默认保留未完成终态证据不标为完成 | 通过：全部缺项、篡改、`integrity_file` 越界与旧运行告警用例均通过；`--inspect-only` 纯只读不启动后端 |
| Python 层闭包固化离线硬件/网络守卫 | 在独立重放子进程内安装完全闭包固化的 PEP 578 `sys.addaudithook`（不依赖可被用户代码改写的模块全局开关或列表），拦截 `socket.__new__`/`socket.connect`/`socket.getaddrinfo`/`http.client`/`urllib.Request`/`httpx`/串口与硬件设备节点访问及 `EmberProbeBridgeProbe`/`HttpBridgeRpcClient`/`BridgeLiveSource`；上层 `assert_hardware_allowed`、`deactivate_offline_replay_guard` 与 `urllib`/`httpx` 包装器均闭包绑定 C 层 `sys.audit` 直入私有记录与 `.runtime` 受保护追加日志句柄 | 通过：12 类绕过与证据清空向量（含 `urllib.request.urlopen`、`build_opener().open`、`http.client.HTTPConnection`、`socket.create_connection`、`deactivate_offline_replay_guard()`、覆写 `is_offline_replay_active`/`assert_hardware_allowed`/`record_blocked_attempt` 后发起 `urlopen`/`httpx`/Bridge 调用及清空 `_BLOCKED_ATTEMPTS`）均被拦截且 `hits = []`、`blocked_attempts >= 1`；连续 5 次中断运行中重放稳定落盘 `interrupted`（退出码 `130`） |
| T18 权限隔离、T16 后台任务隔离与跨平台可移植性 | 核验未初始化工程（`PROJECT_NOT_AUTHORIZED`）、跨工程 `run_id`、路径穿越、符号链接运行目录（`RUN_DIR_SYMLINK_REJECTED`）、`runs_dir` 越界/`.runtime`、超 `[limits]` 超时上限（`RESOURCE_LIMIT_EXCEEDED`）、金丝雀凭据脱敏、WindowsPath 正斜杠跨工作区重放，以及 T16 并行后台任务运行期间执行重放互不干扰；新增 `emberlab replay` 子命令不与既有子命令冲突 | 通过：全部已测试边界拒绝、脱敏、WindowsPath 归一化、跨工作区可移植、T16 后台任务并行隔离与 CLI 兼容性核对通过 |

## 3. 安全与完整性边界说明

1. **运行期离线守卫边界**：`emberlab._replay_worker` 采用独立子进程 + 闭包固化的 PEP 578 `sys.addaudithook` + `.runtime` 受保护追加日志句柄，阻断 Python 层套接字、HTTP/URL 客户端、Bridge/实时流 API、子进程派生、工作区外文件访问及同进程模块全局改写/证据清空尝试；与 T18 一致，该机制运行于同用户 Python 解释器进程内，**不等同于操作系统级容器/seccomp/独立网络命名空间强沙箱**，无法拦截预先加载的恶意原生 C 扩展直接发起内核系统调用。
2. **旧版 T15 运行记录防篡改边界**：T21 起新固化的运行目录均写出 `integrity.json` 覆盖 `metadata.json`、`results.json`、`logs/*`、`snapshot/*`、`input/*` 与 `figures/*`；而早期 T15 产生的、未包含 `integrity.json` 且未声明 `artifacts.integrity_file` 的旧运行虽可继续核对 `snapshot/*`、`input/recording.json`、`input/data.parquet` 与 `figures/*` 的哈希以及状态交叉一致性，**但无法检测事后对 `results.json` 数值字段或 `metadata.json` 文本字段的篡改**。系统会对此类旧运行设置 `integrity_manifest_present = false`、`integrity_verified = false` 并输出明确结构化告警，调用方可通过 `--require-integrity` / `require_integrity_manifest=True` 强制拒绝。

## 4. 明确列出的未验证证据（模拟不等于实测）

以下项目尚未在本次交付中实测，不以软件隔离测试、内置录制样例或离线回放替代：

1. **真实 A7 硬件端到端验收**：尚未使用真实 MCU、普通传感器与真实 EmberProbe 在线采样生成原始实机运行记录，再在真实硬件断开后重启后端完成实机 A7 重放验收。
2. **A9 跨平台真机实测覆盖**：Linux 与 Windows 无硬件软件回放以第 5 节 GitHub Actions 双平台 CI 记录为准；真实硬件跨平台采集与重放仍为未验证项。

## 5. 跨平台 CI 验证记录

以下 GitHub Actions `.github/workflows/ci.yml` 跨平台全量验证对应合并 `origin/main`（`9250d3f`，含 T16）后的代码提交 `92454e576fbe6f54d9659703cad7c915a7514228`（PR `#46`，四项检查全绿；后续提交仅回填本节真实 CI 链接）：

| 触发事件 | 运行链接 | `ubuntu-latest` | `windows-latest` | 覆盖结果 |
| --- | --- | --- | --- | --- |
| `push` | [Run 51915411704](https://github.com/cmz488/emberprobe_lab/actions/runs/51915411704) | [SUCCESS (Job 160510049570)](https://github.com/cmz488/emberprobe_lab/actions/runs/51915411704/job/160510049570) | [SUCCESS (Job 160510049829)](https://github.com/cmz488/emberprobe_lab/actions/runs/51915411704/job/160510049829) | 双平台 `ruff check .`、`pytest`（`365 passed, 5 skipped`，含 T21 14 项、T16 并行后台任务及 T01–T19 全量）与 `smoke_install_and_doctor.py` 全绿 |
| `pull_request` | [Run 51915415144](https://github.com/cmz488/emberprobe_lab/actions/runs/51915415144) | [SUCCESS (Job 160510061312)](https://github.com/cmz488/emberprobe_lab/actions/runs/51915415144/job/160510061312) | [SUCCESS (Job 160510061583)](https://github.com/cmz488/emberprobe_lab/actions/runs/51915415144/job/160510061583) | 双平台 `ruff check .`、`pytest`（`365 passed, 5 skipped`，含 T21 14 项、T16 并行后台任务及 T01–T19 全量）与 `smoke_install_and_doctor.py` 全绿 |

- 历史参考：合入 `origin/main` 前最终加固提交 `75908bd2fd989caa60c8d0a87f65814ddcd76d71` 同样双平台四项全绿（[Run 51913461774](https://github.com/cmz488/emberprobe_lab/actions/runs/51913461774) 与 [Run 51913468561](https://github.com/cmz488/emberprobe_lab/actions/runs/51913468561)）。

## 6. 复现命令

```bash
uv run --locked ruff check .
uv run --locked pytest -v tests/test_offline_replay.py
uv run --locked pytest
uv run --locked python scripts/smoke_install_and_doctor.py --output /tmp/t21-smoke.json
uv run --locked python scripts/verify_replay_t21.py --output /tmp/t21-verify.json
```
