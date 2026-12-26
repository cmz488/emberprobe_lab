# v0.1 T18 执行权限、边界校验与双工程隔离验证记录

对应 Issue `#19`（验收 `A8`：双工程并行运行，变量、任务、产物与凭据互不混用；脚本归属、文件与资源边界受检查，越界请求被拒绝且日志脱敏；重启、崩溃或资源耗尽时另一工程继续正常运行）。

> **范围与真机声明**：本票全部验证均在 `/tmp` 下新建的隔离测试工程内通过真实独立子进程执行：`hardware_executed = false`、`real_credentials_used = false`、`isolated_temp_projects_only = true`。未操作任何真实 MCU 设备、未使用真实凭据、未修改其他工程或现有用户服务。**软件与隔离工程测试不等同于真机实测或 OS 级容器强沙箱。**

## 1. 本地验证环境与基线

- 合并基线：`origin/main`（`42ba5f2`，含 T13 / T14 / T15 / T17 / T19）；对应已验证代码提交 `2354f600db7ab7259800025883039b63b5c50e33`
- 本地环境：`Linux-7.3.9-arch1-1-x86_64-with-glibc2.44` / Python `3.12.12` / `uv` 锁定环境（`pyproject.toml` 与 `uv.lock` 零新增依赖）
- 自动化测试入口：[tests/test_execution_isolation.py](../../tests/test_execution_isolation.py)（7 项单元与真实跨进程集成测试，含合并 T19 后 MCP `lab.execute` 与 T15 固化路径受 T18 配额/守卫/审计/任务隔离回归）；本地设置 `EMBERPROBE_UPSTREAM_T19_DEV_DIR` 与 `EMBERPROBE_UPSTREAM_T19_BASE_DIR` 时全量回归为 `342 passed, 4 skipped`（含 T19 上游无设备开发副本回环、T15 脚本固化、T14 持久 Kernel 与 T17 流式韧性）
- 独立验证脚本：[scripts/verify_isolation_t18.py](../../scripts/verify_isolation_t18.py)（对全部关键隔离/拒绝/故障项逐项断言，任意退化均返回非零退出码）
- 脱敏结构化证据：[docs/evidence/t18-isolation-verification.json](./t18-isolation-verification.json)

## 2. 验收项实测覆盖摘要（A8 / Issue #19）

| 验收维度 | 覆盖机制与真实子进程验证点 | 实测结果（脱敏） |
| --- | --- | --- |
| 并行工程身份、凭据与环境隔离 | 双工程并发启动；核验独立 `backend_id` / `PID` / `kernel_id` / `kernel_pid` / 本地端口 / `token` / `connection_file` / `.runtime`（POSIX `0700`/`0600`）；三重请求头鉴权（UTF-8 字节级常量时间 Bearer Token 比对 + `X-EmberLab-Workspace` + 必填 `X-EmberLab-Backend-Id`）；剥离宿主凭据与代理环境变量（`*TOKEN*`/`*SECRET*`/`GITHUB_TOKEN`/`EMBERPROBE_BRIDGE_*`/`SSH_*`/`GPG_*`/`DBUS_SESSION_BUS_ADDRESS`/`KUBECONFIG`/`DOCKER_*`/`NETRC`/`HTTP(S)_PROXY` 等）；不写入 `$HOME` | 全部通过：跨工程 Token / 伪造 Token / 非 ASCII Bearer（`Bearer 中文令牌`）均返回 `401 UNAUTHORIZED` 且零 `TypeError`；错工作区返回 `403 PROJECT_MISMATCH`；缺失或错误 `X-EmberLab-Backend-Id` 返回 `403 BACKEND_MISMATCH`；Bridge 跨工作区显式实例返回 `BRIDGE_WORKSPACE_MISMATCH` 且零凭据泄露 |
| 变量、隔离任务与产物隔离 | 双工程并行在各自持久 Kernel 读写同名与私有变量；双工程各自提交独立隔离后台任务（`emberlab tasks` / `submit_project_task`），核验任务列表、查询、暂停/恢复/停止互不串扰；产物路径严格限定于 `<workspace>/emberlab/<runs_dir>` | 全部通过：变量隔离 `A False` / `B False`；跨工程 `get_task`/`control_task` 返回 `404 TASK_NOT_FOUND`；POSIX 上 `pause` 以 `SIGSTOP` 抢占挂起非协作循环并由 `SIGCONT` 恢复，Windows 上以检查点协作方式暂停（`pause_mode` 明确标注）；跨工程读写产物被 `ARTIFACT_OUTSIDE_RUNS_DIR` 拒绝 |
| 脚本归属、路径配置与运行期守卫 | 校验脚本必须归属当前工程受控脚本目录（`scripts_dir`/`experiments_dir`/`algorithms_dir`）、为 `.py` 普通文件、无符号链接逃逸且不触及 `.runtime`/`.git`/`.emberprobe`/`.agents`；校验 `lab.toml` 的 `[paths]` 防绝对路径、`..` 穿越、符号链接逃逸与受限目录；在 Kernel 与任务工作进程中安装 PEP 578 `sys.addaudithook` 并清理底层句柄，拦截越界文件读写/`os.chdir`/`matplotlib.savefig` 以及 `subprocess.Popen`、`subprocess._fork_exec`、`_winapi.CreateProcess`、`os.system`、`os.exec`、`os.posix_spawn`、`os.fork`、`os.forkpty`、`os.spawn`、`os.startfile`、`pty.spawn`、高危 `ctypes` 加载/符号/调用/原始内存事件（`ctypes.dlopen`、`ctypes.dlsym`、`ctypes.dlsym/handle`、`ctypes.call_function`、`ctypes.cdata`、`ctypes.string_at` 等）和 `_posixsubprocess` 导入，拦截记录为 `RUNTIME_GUARD_REJECTED` 脱敏审计事件 | 全部通过：跨工程脚本与 `../` 穿越返回 `SCRIPT_OUTSIDE_WORKSPACE`；符号链接逃逸返回 `SYMLINK_ESCAPE_REJECTED`；`.runtime/backend.json` 返回 `RESTRICTED_PATH_REJECTED`；目录外文件返回 `SCRIPT_OUTSIDE_ALLOWED_DIR`；Kernel 与任务工作进程内越界读取、跨工程 `savefig`、`subprocess.run`、`subprocess._fork_exec`、`os.system`、`ctypes.CDLL`、`_ctypes.dlsym`/`_ctypes.call_function`、`_winapi.CreateProcess` 与 `_posixsubprocess` 均抛 `PermissionError`，工程 B 变量与凭据未被窃取或改写 |
| 资源边界与日志脱敏 | 支持 `lab.toml` 可选 `[limits]`（`max_execute_timeout_s`、`max_code_bytes`、`max_script_bytes`、`max_output_chars`、`max_artifact_bytes`、`max_concurrent_tasks`、`max_memory_mb`、`max_cpu_time_s`）；请求体超 2 MiB 在限额内排空防 Windows TCP RST 并返回 `413 BODY_TOO_LARGE`；`stdout`、`stderr`、`result_text`、`display_data` 与 `error.evalue`/`traceback` 全部受 `max_output_chars` 截断并标记 `truncated=true`；POSIX 下 `RLIMIT_AS`/`RLIMIT_CPU` 将 soft 与 hard 上限同时锁定为 `effective` 防止代码自行抬升；Windows 下在真实内核进程内经 64 位 Win32 Job Object 施加 `JOB_OBJECT_LIMIT_PROCESS_MEMORY`；单工程脱敏审计落盘 `.runtime/audit.jsonl`（`0600`、512 KiB 有界） | 全部通过：代码/脚本体积、超时、并发任务超限返回 `403 RESOURCE_LIMIT_EXCEEDED`；大 `stdout` / `result_text` / `display` / 异常回溯均截断并标记 `truncated=true`；Kernel 内尝试 `resource.setrlimit` 抬升上限被 `ValueError`/`OSError` 拒绝；金丝雀扫描确认全部日志、审计与响应零明文凭据泄露，外部路径脱敏为 `<EXTERNAL_PATH>/<basename>` |
| 重启、崩溃、孤儿清理与资源耗尽不串扰 | 工程 A 依次经历 Kernel 重置、CPU 死循环 + `409 KERNEL_BUSY` 队列塞满、512 MiB 内存分配触发 `max_memory_mb = 256` 限额（`MemoryError`）、Kernel 强退（`os._exit` -> `dead`）、后端强杀（`SIGKILL`/`TerminateProcess` -> `stale`）后恢复；任务工作进程在 Linux 绑定 `PR_SET_PDEATHSIG` + stdin EOF/父 PID 监控，在 Windows 绑定 `KILL_ON_JOB_CLOSE` Job + stdin EOF/父 PID 监控，后端强杀后立即退出零孤儿残留 | 全部通过：工程 A 重置时保留独立后台任务；后端强杀后孤儿工作进程立即退出且目标文件写入停止；工程 B 的 PID、Kernel PID、代次、交互变量与后台任务全程未受影响 |

## 3. 安全边界与跨平台实现说明

- **运行期 `sys.addaudithook` 边界**：`emberlab._kernel_launcher` 与 `emberlab._task_worker` 通过 PEP 578 审计钩子与底层句柄清理拦截 Python 层文件越界、进程派生（`subprocess`/`subprocess._fork_exec`/`_winapi.CreateProcess`/`os.system`/`fork`/`exec`/`spawn`/`os.startfile`）、跨进程信号（`os.kill`/`os.killpg`/`signal.pthread_kill`）、`_posixsubprocess` 及高危 `ctypes` 加载/调用事件（`ctypes.dlopen`/`dlsym`/`dlsym/handle`/`call_function`/`cdata`/`string_at` 等；放行 Windows `ipykernel.compiler` 每次编译单元格所需的无害 `ctypes.create_unicode_buffer` 缓冲分配），但该机制仍运行于同用户 Python 解释器进程内，**不等同于操作系统级容器/seccomp/AppArmor/独立用户强沙箱**，不含网络出站（`socket`/HTTP）拦截，亦无法阻止预先加载或恶意编译的原生 C 扩展直接发起内核系统调用。
- **跨平台暂停语义**：POSIX（Linux）使用 `SIGSTOP`/`SIGCONT` 对隔离任务子进程执行抢占式挂起与恢复（对非协作循环同样生效，`pause_mode = "preemptive_signal"`）；Windows 下因缺少原生 `SIGSTOP`，暂停为检查点协作式（`pause_mode = "cooperative_checkpoint"`，仅在任务调用 `emberlab_checkpoint()`/`emberlab_sleep()` 时生效）。
- **跨平台内存上限机制**：Linux 下在 `ipykernel` 事件循环就绪后按 `VmSize + max_memory_mb` 将 `RLIMIT_AS` 的 soft 与 hard 上限同时锁定（并同时锁定 `RLIMIT_CPU` hard limit）；Windows 下在真实内核进程初始化后通过 64 位 Win32 Job Object（`JOB_OBJECT_LIMIT_PROCESS_MEMORY`）限制提交内存。

## 4. 明确列出的未验证证据（模拟不等于实测）

1. **真实 MCU 硬件与真实 EmberProbe 凭据联调**：本票仅在 `/tmp` 隔离无硬件测试工程内使用虚拟测试令牌完成软件与进程级隔离验证，未触及真实设备、真实凭据或现有用户服务；实机在线分析与性能对照将在 T23（Issue `#24`）单独留证。
2. **OS 级容器 / seccomp / AppArmor / 独立用户强隔离沙箱与网络出站隔离**：当前实现依赖同用户进程隔离与 Python 解释器层 PEP 578 守卫，不含网络出站（`socket`/HTTP）隔离，亦不含对抗恶意原生 C 扩展或直接系统调用的容器/内核级强制沙箱。
3. **工作区操作系统级磁盘配额**：当前对单次请求体、脚本、输出、单产物与审计日志实施有界限制，不对工程目录施加文件系统级总磁盘配额（filesystem quota）。
4. **Windows 平台抢占式任务挂起**：Windows 下任务暂停采用检查点协作模式，非协作死循环任务须通过 `stop` 终止（POSIX 已支持 `SIGSTOP`/`SIGCONT` 抢占挂起）。
5. **T16 完整流式窗口后台任务联合复测**：本票交付并验证工程级隔离后台任务控制边界；完整的快照/滚动/累积流式窗口任务与 `Latest`/`Complete`/`Stop` 策略由 T16（Issue `#17`）交付，后续需在其合并后补充联合回归。

## 5. 跨平台 CI 验证记录

以下 GitHub Actions 跨平台全量验证对应合并 `origin/main`（`42ba5f2`，含 T19）后的代码提交 `2354f600db7ab7259800025883039b63b5c50e33`（PR `#42`，四项检查全绿；后续提交仅同步本节 CI 链接与测试计数说明）：

| 触发事件 | 运行链接 | `ubuntu-latest` | `windows-latest` | 覆盖结果 |
| --- | --- | --- | --- | --- |
| `push` | [Run 51898413874](https://github.com/cmz488/emberprobe_lab/actions/runs/51898413874) | [SUCCESS (Job 160455910275)](https://github.com/cmz488/emberprobe_lab/actions/runs/51898413874/job/160455910275) | [SUCCESS (Job 160455910024)](https://github.com/cmz488/emberprobe_lab/actions/runs/51898413874/job/160455910024) | 双平台 `ruff`、`pytest`（`341 passed, 5 skipped`，含 T13/T14/T15/T17/T18/T19 全量与 MCP+T18 边界回归）与 `smoke_install_and_doctor.py` 全绿 |
| `pull_request` | [Run 51898418116](https://github.com/cmz488/emberprobe_lab/actions/runs/51898418116) | [SUCCESS (Job 160455922948)](https://github.com/cmz488/emberprobe_lab/actions/runs/51898418116/job/160455922948) | [SUCCESS (Job 160455922609)](https://github.com/cmz488/emberprobe_lab/actions/runs/51898418116/job/160455922609) | 双平台 `ruff`、`pytest`（`341 passed, 5 skipped`，含 T13/T14/T15/T17/T18/T19 全量与 MCP+T18 边界回归）与 `smoke_install_and_doctor.py` 全绿 |

- **本地与 CI 计数差异说明**：本地配置 `EMBERPROBE_UPSTREAM_T19_DEV_DIR` 与 `EMBERPROBE_UPSTREAM_T19_BASE_DIR` 运行全量 `pytest` 为 `342 passed, 4 skipped`（含 `test_t19_real_dev_copy_loopback_integration` 真实上游开发副本回环）；GitHub Actions CI 未提供该本地开发副本环境变量，因而该 1 项回环测试按原有用例条件跳过，双平台实测均为 `341 passed, 5 skipped`，未放宽或删除任何测试。
- 历史参考：合并 T19 前 `460b8b1` 的双平台四项全绿记录为 [Run 51895265497](https://github.com/cmz488/emberprobe_lab/actions/runs/51895265497) 与 [Run 51895268661](https://github.com/cmz488/emberprobe_lab/actions/runs/51895268661)（`332 passed, 4 skipped`）。

## 6. 复现命令

```bash
uv run --locked ruff check .
uv run --locked pytest -v tests/test_execution_isolation.py
uv run --locked pytest
uv run --locked python scripts/verify_isolation_t18.py --output /tmp/t18-verify.json
```
