# v0.1 T21 断开设备后离线重放运行验证记录

对应 Issue `#22`（验收 `A7`、`A9`：在 T15 固化运行快照之上，结合 T18 工程权限与执行隔离边界，实现后端停机并清空临时缓存、脱离设备后从持久副本离线创建新运行；不覆盖旧记录、保留父子标识、按预登记容差判定并输出差异报告，处理缺项、篡改、取消、超时、失败与无权限，零硬件/Bridge 调用）。

> **范围与真机声明**：本票全部本地与 CI 验证均在 `/tmp` 隔离测试工程内通过真实独立子进程执行：`hardware_executed = false`、`real_credentials_used = false`、`isolated_temp_projects_only = true`。未操作任何真实 MCU 设备、未使用真实凭据、未修改其他工程或现有用户服务。**软件测试、内置录制样例与隔离回放不等同于真实硬件 A7 实测。**

## 1. 本地验证环境与基线

- 合并基线：`origin/main`（`a098220`，已包含 T15 / T17 / T18 / T19）
- 本地环境：`Linux-7.3.9-arch1-1-x86_64-with-glibc2.44` / Python `3.12.12` / `uv` 锁定环境（`pyproject.toml` 与 `uv.lock` 零新增依赖）
- 自动化测试入口：[tests/test_offline_replay.py](../../tests/test_offline_replay.py)（7 项真实独立子进程 CLI 与 SDK 集成/单元测试）
- 独立验证脚本：[scripts/verify_replay_t21.py](../../scripts/verify_replay_t21.py)
- 脱敏结构化证据：[docs/evidence/t21-replay-verification.json](./t21-replay-verification.json)
- 本地全量验证结果：
  - `uv run --locked ruff check .`：全部通过；
  - 新增与修改文件控制流嵌套深度 AST 核查：全部 `<= 2`；
  - `uv run --locked pytest -q`：全量 `348 passed, 5 skipped`（未配置本地上游 T19 开发副本环境变量时与 CI 跳过条件一致，含 T21 新增 7 项测试及 T01–T19 全部既有测试）；
  - `uv run --locked python scripts/smoke_install_and_doctor.py --output /tmp/t21-smoke.json`：通过（`passed = true`）；
  - `uv run --locked python scripts/verify_replay_t21.py --output docs/evidence/t21-replay-verification.json`：通过（`passed = true`）。

## 2. 验收项软件实测覆盖摘要（Issue #22 / 软件侧 A7 & A9）

| 验收维度 | 实现与验证点 | 本地实测结果（隔离工程） |
| --- | --- | --- |
| 停机清缓存与脱离原始路径离线重放 | `emberlab init` -> `start` -> `submit`（固化代码、配置、`lab.toml`/`channels.toml`/`experiment.toml`、`dependencies.json`/`uv.lock`、`recording.json`/`data.parquet`/`input_manifest.json`、`integrity.json`、日志与静态图）-> `stop` -> 彻底删除 `.runtime` -> 删除原始脚本与原始录制文件、修改工作区 `channels.toml` -> `emberlab replay <ws> <run_id> --require-input --json` | 通过：`verdict = "matched"`、`within_tolerance = true`、`code_executed = true`，独立命名空间执行不依赖原脚本/原输入或内存对象 |
| 父子标识、不可变旧记录与容差差异报告 | 新运行分配新 `run_id` 并在 `metadata.json` / `results.json` / `replay_report.json` / `emberlab runs` 记录 `parent_run_id`；重放前后对父目录全部文件做 SHA-256 逐字节校验；支持全局 `--abs-tol`/`--rel-tol` 与 `--tolerance` 单字段覆盖，输出数据区间、配置、版本、数值差值与图表差异；超容差返回 `tolerance_exceeded`（退出码 `1`） | 通过：父目录全部文件 SHA-256 零变动；容差内通过、超容差拒判、单字段覆盖通过、依赖交互内存变量的片段在隔离命名空间下明确 `NameError` |
| 缺项列明、防篡改阻断与取消/失败证据保留 | 删除持久化 `recording.json`/`data.parquet`/`code.py`/`config.json`/`uv.lock` 或无输入加 `--require-input` 均返回 `missing_materials`（不以当前目录数据顶替）；篡改代码、输入 JSON/Parquet/Manifest、`results.json`、`metadata.json` 或删除 `integrity.json` 均返回 `tampered` 且 `code_executed = false`；`--inspect-only` 纯只读不启动后端；`failed` 父运行复现并保留失败证据（`failure_reproduced`）；`interrupted`/`timeout` 父运行默认保留未完成终态证据（`incomplete_parent_preserved`，退出码 `130`/`1`），不标为 `completed` | 通过：全部缺项与篡改向量被拦截且零执行；失败/中断/超时证据独立保留；损坏 JSON 返回结构化错误且无未捕获 Traceback |
| 零硬件调用与离线守卫 | 新增运行期离线守卫 `emberlab._offline_guard`，在 `EmberProbeBridgeProbe`、`HttpBridgeRpcClient`、`probe_bridge_realtime_capability`、`BridgeLiveSource.connect`、`inspect_workspace_realtime`、`urllib.request.urlopen` 与 `httpx.Client.send` 拦截一切硬件/Bridge/网络请求并抛出 `OfflineReplayHardwareBlockedError` | 通过：向本地计数回环 HTTP 服务发起尝试被全部拦截，目标收到 `0` 次请求，T18 脱敏审计写入 `OFFLINE_REPLAY_HARDWARE_BLOCKED` |
| T18 权限隔离、CLI 兼容与跨目录可移植性 | 未初始化工程拒绝（`PROJECT_NOT_AUTHORIZED`、不落盘不启动后端）；跨工程 `run_id`、路径穿越、符号链接运行目录（`RUN_DIR_SYMLINK_REJECTED`）、`runs_dir` 越界/`.runtime`、超 `[limits]` 超时上限（`RESOURCE_LIMIT_EXCEEDED`）均被拒绝；金丝雀凭据脱敏为 `[REDACTED]`；复制运行目录到新工程并删除原工程后仍可重放（`workspace_changed = true`）；新增 `emberlab replay` 子命令不与既有 14 个子命令冲突 | 通过：全部越界拒绝、脱敏、跨目录可移植与 CLI 兼容性核对通过 |

## 3. 明确列出的未验证证据（模拟不等于实测）

以下项目尚未在本次交付中实测，不以软件隔离测试、内置录制样例或离线回放替代：

1. **真实 A7 硬件端到端验收**：尚未使用真实 MCU、普通传感器与真实 EmberProbe 在线采样生成原始实机运行记录，再在真实硬件断开后重启后端完成实机 A7 重放验收。
2. **A9 跨平台真机实测覆盖**：Linux 与 Windows 无硬件软件回放以 GitHub Actions 双平台 CI 为准（待本次推送后回填真实 CI 运行链接）；真实硬件跨平台采集与重放仍为未验证项。

## 4. 跨平台 CI 验证记录

待推送分支并触发 GitHub Actions `.github/workflows/ci.yml`（`ubuntu-latest` 与 `windows-latest`）后回填真实运行链接与结果。

## 5. 复现命令

```bash
uv run --locked ruff check .
uv run --locked pytest -v tests/test_offline_replay.py
uv run --locked pytest
uv run --locked python scripts/smoke_install_and_doctor.py --output /tmp/t21-smoke.json
uv run --locked python scripts/verify_replay_t21.py --output /tmp/t21-verify.json
```
