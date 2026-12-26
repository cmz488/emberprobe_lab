# v0.1 T18 执行权限、边界校验与双工程隔离验证记录

对应 Issue `#19`（验收 `A8`：双工程并行运行，变量、任务、产物与凭据互不混用；脚本归属、文件与资源边界受检查，越界请求被拒绝且日志脱敏；重启、崩溃或资源耗尽时另一工程继续正常运行）。

> **范围与真机声明**：本票全部验证均在 `/tmp` 下新建的隔离测试工程内通过真实独立子进程执行：`hardware_executed = false`、`real_credentials_used = false`、`isolated_temp_projects_only = true`。未操作任何真实 MCU 设备、未使用真实凭据、未修改其他工程或现有用户服务。**软件与隔离工程测试不等同于真机实测或 OS 级容器强沙箱。**

## 1. 本地验证环境与基线

- 基线提交：`origin/main`（`49fcf6b`，已合并 T14 持久 Kernel 后端与跨进程 CLI）
- 本地环境：`Linux-7.3.9-arch1-1-x86_64-with-glibc2.44` / Python `3.12.12` / `uv` 锁定环境（`pyproject.toml` 与 `uv.lock` 零新增依赖）
- 自动化测试入口：[tests/test_execution_isolation.py](../../tests/test_execution_isolation.py)（5 项单元与真实跨进程集成测试）与既有全量回归测试（含 [tests/test_persistent_kernel_cli.py](../../tests/test_persistent_kernel_cli.py) 等）
- 独立验证脚本：[scripts/verify_isolation_t18.py](../../scripts/verify_isolation_t18.py)
- 脱敏结构化证据：[docs/evidence/t18-isolation-verification.json](./t18-isolation-verification.json)

## 2. 验收项实测覆盖摘要（A8 / Issue #19）

| 验收维度 | 覆盖机制与真实子进程验证点 | 实测结果（脱敏） |
| --- | --- | --- |
| 并行工程身份与凭据隔离 | 两个隔离工程 `iso_alpha` / `iso_beta` 并发启动；核验独立 `backend_id` / `PID` / `kernel_id` / `kernel_pid` / 本地端口 / `token` / `connection_file` / `.runtime`（POSIX `0700`/`0600`）；三重请求头校验（Bearer Token + `X-EmberLab-Workspace` + 强制 `X-EmberLab-Backend-Id`）；宿主敏感环境变量（`*TOKEN*`/`*SECRET*`/`GITHUB_TOKEN`/`EMBERPROBE_BRIDGE_*` 等）在拉起后端与 Kernel 前剥离；不写入 `$HOME` | 全部通过：跨工程 Token 返回 `401 UNAUTHORIZED`；错工作区返回 `403 PROJECT_MISMATCH`；缺失或错误 `X-EmberLab-Backend-Id` 返回 `403 BACKEND_MISMATCH`；Bridge 注册表跨工作区显式实例返回 `BRIDGE_WORKSPACE_MISMATCH` 且零凭据泄露 |
| 变量、隔离任务与产物隔离 | 双工程并行在各自持久 Kernel 读写同名与私有变量；双工程各自提交独立隔离后台任务（`emberlab tasks` / `submit_project_task`），核验任务列表、查询、暂停/恢复/停止互不串扰；产物路径强制校验在各自 `<workspace>/emberlab/<runs_dir>` 内 | 全部通过：变量隔离 `A False` / `B False`；跨工程 `get_task`/`control_task` 返回 `404 TASK_NOT_FOUND`；暂停/停止工程 A 任务时工程 B 任务持续写入心跳；跨工程读写产物被 `ARTIFACT_OUTSIDE_RUNS_DIR` 拒绝 |
| 脚本归属、路径配置与运行期文件守卫 | 校验脚本必须归属当前工程受控脚本目录（`scripts_dir`/`experiments_dir`/`algorithms_dir`）、为 `.py` 普通文件、无符号链接逃逸且不触及 `.runtime`/`.git`/`.emberprobe`/`.agents`；校验 `lab.toml` 的 `[paths]` 不得使用绝对路径、`..` 穿越、符号链接逃逸或指向受限目录；在 Kernel 与任务工作进程中安装 PEP 578 `sys.addaudithook` 工程文件边界守卫，覆盖代码片段、脚本与 `matplotlib.savefig` | 全部通过：跨工程绝对路径与 `../` 穿越返回 `SCRIPT_OUTSIDE_WORKSPACE`；符号链接逃逸返回 `SYMLINK_ESCAPE_REJECTED`；`.runtime/backend.json` 返回 `RESTRICTED_PATH_REJECTED`；受控目录外文件返回 `SCRIPT_OUTSIDE_ALLOWED_DIR`；运行期片段/脚本读写他工程文件、读取任一 `backend.json`、`savefig` 越界或 `os.chdir` 越界均抛出 `PermissionError` |
| 资源边界与日志脱敏 | 支持 `lab.toml` 可选 `[limits]`（`max_execute_timeout_s`、`max_code_bytes`、`max_script_bytes`、`max_output_chars`、`max_artifact_bytes`、`max_concurrent_tasks`、`max_memory_mb`、`max_cpu_time_s`）；请求体超 2 MiB 返回 `413 BODY_TOO_LARGE`；单工程脱敏审计日志落盘 `.runtime/audit.jsonl`（`0600`、512 KiB 有界截断）并支持 `emberlab audit` 查询 | 全部通过：代码/脚本超体积、超时超限、并发任务超限返回 `403 RESOURCE_LIMIT_EXCEEDED`；输出洪泛截断且 `truncated=true`；金丝雀扫描确认 `backend.log`、`kernel.log`、`audit.jsonl`、HTTP 错误响应与 CLI 输出零明文凭据泄露，外部路径脱敏为 `<EXTERNAL_PATH>/<basename>` |
| 重启、崩溃与资源耗尽不串扰 | 工程 A 依次经历 Kernel 重置（`emberlab restart`）、CPU 死循环 + `409 KERNEL_BUSY` 排队塞满、512 MiB 内存分配触发 `max_memory_mb = 256` 限额（`MemoryError`）、Kernel 强退（`os._exit` -> `dead`）与后端进程强杀（`SIGKILL` -> `stale`）后恢复；全程监测工程 B 的 PID、Kernel PID、变量、执行响应与运行中后台任务 | 全部通过：工程 A 重置时自身独立后台任务保留，故障后均可按状态恢复；工程 B 的 PID、Kernel PID、代次、交互变量与后台任务全程未受影响且低延迟响应 |

## 3. 安全边界诚实说明

- **运行期 `sys.addaudithook` 边界**：`emberlab._kernel_launcher` 与 `emberlab._task_worker` 在启动完成后安装 PEP 578 `sys.addaudithook` 文件守卫，能有效拦截 Python 层 `open`、`pathlib`、`os.*`、`shutil.*`、`matplotlib.savefig` 等正常及误操作越界访问；但该机制位于 Python 解释器进程内，**不等同于操作系统级容器/seccomp/AppArmor/独立用户隔离沙箱**，无法阻止恶意原生 C 扩展或直接系统调用绕过 Python 审计钩子。
- **跨平台内存上限机制**：Linux 下在 `ipykernel` 事件循环就绪后按 `VmSize + max_memory_mb` 施加 `RLIMIT_AS` 增量上限（避免多核 OpenBLAS/ZMQ 虚拟地址预留误伤启动）；Windows 下通过 Win32 Job Object（`JOB_OBJECT_LIMIT_PROCESS_MEMORY`）限制子进程提交内存。

## 4. 明确列出的未验证证据（模拟不等于实测）

以下事项尚未在本次交付中完成实测，明确列出以防过度宣称：

1. **真实 MCU 硬件与真实 EmberProbe 凭据联调**：本票严格限定在 `/tmp` 隔离无硬件测试工程内，未触及真实设备、真实凭据或现有用户服务，真实硬件在线分析与性能对照将在 T23（Issue `#24`）单独留证。
2. **OS 级容器 / seccomp / AppArmor 强隔离沙箱**：当前实现提供工程级进程隔离、三重鉴权、环境变量清洗、路径策略校验、PEP 578 运行期守卫与 OS 资源配额，不包含对抗恶意原生二进制代码的容器/内核级强制沙箱。
3. **T16 完整流式窗口后台任务联合复测**：本票基于已合并的 T14 持久 Kernel 交付并验证了工程级隔离后台任务与控制边界；完整的快照/滚动/累积流式窗口任务与 `Latest`/`Complete`/`Stop` 策略由独立票据 T16（Issue `#17`）交付，后续需在其合并后补充联合回归。
4. **Windows 平台双工程实测**：本地环境为 Linux；Windows 跨平台测试以本 PR 的 GitHub Actions `windows-latest` CI 实跑结果为准，待推送后按实际 CI 运行链接回填复核。

## 5. 复现命令

```bash
uv run --locked ruff check .
uv run --locked pytest -v tests/test_execution_isolation.py
uv run --locked pytest
uv run --locked python scripts/verify_isolation_t18.py --output /tmp/t18-verify.json
```
