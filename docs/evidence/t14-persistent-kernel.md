# v0.1 T14 持久化 Kernel 后端与跨进程 CLI 验证记录

对应 Issue `#15`（验收 `A4`：人工接管中的工程后端启停、跨终端变量持久化、跨工程隔离、前台计算中断与 Kernel 重置）。

## 已验证范围（Linux 本地 + GitHub Actions Linux / Windows 跨平台实测）

- 本地实测环境：`Linux-7.3.9-arch1-1-x86_64-with-glibc2.44` / Python `3.12.12` / `ipykernel 7.4.0` / `jupyter-client 8.10.0` / `uv` 锁定环境
- 跨平台 CI 验证：GitHub Actions `.github/workflows/ci.yml`
  - `ubuntu-latest` 与 `windows-latest` 实跑全量 `ruff check .`、`pytest`（合并 T13 后共 `295 passed, 3 skipped`，含 `tests/test_persistent_kernel_cli.py` 全部 10 项测试）与 `scripts/smoke_install_and_doctor.py`；
  - Windows + Linux 双平台实测通过记录（commit `994b87262500fb1b5b450fb64f543040c58f0095`，4/4 全部通过）：
    - `push` Run [`51882727282`](https://github.com/cmz488/emberprobe_lab/actions/runs/51882727282)（`ubuntu-latest` Job [`160405654567`](https://github.com/cmz488/emberprobe_lab/actions/runs/51882727282/job/160405654567)、`windows-latest` Job [`160405654939`](https://github.com/cmz488/emberprobe_lab/actions/runs/51882727282/job/160405654939)）；
    - `pull_request` Run [`51882731711`](https://github.com/cmz488/emberprobe_lab/actions/runs/51882731711)（`windows-latest` Job [`160405668149`](https://github.com/cmz488/emberprobe_lab/actions/runs/51882731711/job/160405668149)、`ubuntu-latest` Job [`160405668410`](https://github.com/cmz488/emberprobe_lab/actions/runs/51882731711/job/160405668410)）。
- 测试入口：`tests/test_persistent_kernel_cli.py`（全部通过真实独立 `emberlab` 子进程与隔离测试工程执行，非进程内 mock 替代）

| 验收条目 | 真实 CLI 实测覆盖内容 | 平台与结果 |
| --- | --- | --- |
| CLI 手动启停与状态查询 | `emberlab status`、`emberlab start`（重复启动幂等复用、并发启动单实例锁、分段握手重试防 ZMQ slow-joiner）、`emberlab stop`（幂等停机与运行态清理）、`emberlab doctor` 兼容性、自定义 `KernelSpecManager` 注入 `emberlab._kernel_launcher` 实证 | Linux / Windows 均通过 |
| 跨终端断开重连与变量复用 | 终端 A 通过 `emberlab connect` 交互 REPL（支持多行复合语句如 `def` 块）定义变量、函数与导入模块并 `:quit` 断开；终端 B/C 新子进程通过 `emberlab connect -c` 及 `-c -` 复读原变量与函数，异常后上下文保留 | Linux / Windows 均通过 |
| 跨工程隔离与授权/凭据边界 | 双工程并行启动验证独立 PID / Kernel PID / 端口 / Bearer Token、变量互不可见、跨工程 `X-EmberLab-Workspace`（403）与错 Token（401）拒绝、未初始化目录拦截、符号链接/篡改/陈旧 `backend.json` 拦截或恢复、输出与日志不泄露 Token、不写入 `$HOME/.ipython` 等用户目录 | Linux / Windows 均通过 |
| 前台计算中断、排队限时与状态说明 | 进程 A 运行长 `time.sleep(30)`，进程 B 查询 `status=busy` 后执行 `emberlab interrupt`，进程 A 立即以退出码 130 与 `KeyboardInterrupt` 终止（Windows 经由内核内本地回环令牌中断通道与主线程 sleep 唤醒桥生效），中断前变量保留并明确说明影响范围；排队等待超过 `--timeout` 的 `execute` 请求以 `409 KERNEL_BUSY` 立即拒收且不发生延迟副作用；单次执行自身 `--timeout` 超时中断后 Kernel 仍可用 | Linux / Windows 均通过 |
| Kernel 重置与崩溃恢复 | `emberlab restart` 递增代次并替换 Kernel PID、清空旧交互变量、保留工程后端并明确说明影响范围；覆盖 `busy` 态重置与 Kernel 进程崩溃（`dead`）后重置恢复 | Linux / Windows 均通过 |

## 已知边界与安全限制

- **`backend.json` 被外部篡改时的 fail-closed 策略**：若 `<workspace>/emberlab/.runtime/backend.json` 中的 `workspace` 字段被篡改指向其他工程，或 `token` 字段被外部破坏导致本地后端返回 `401 UNAUTHORIZED` / `403 PROJECT_MISMATCH`，CLI 默认 fail-closed 拒绝连接与停机，避免无鉴权终止未知 PID 或跨工程误操作。此时需人工核对原后端进程归属、手工终止原进程并删除损坏的 `backend.json` 后重新执行 `emberlab start`。

## 明确列出的未验证证据（模拟不等于实测）

以下项目尚未在本次交付中实测，不以无硬件测试或模拟结果替代：

1. **真实 MCU 硬件与上游 EmberProbe 联调**：本票严格限定在隔离无硬件测试工程内，未触及真实设备、真实凭据或现有用户服务；在线采样与上游联调不在 T14 范围。
2. **A4 其余后续票据能力**：正式脚本提交与运行快照固化（T15 / Issue `#16`）、并行后台任务管理（T16 / Issue `#17`）及 EmberProbe MCP 接入（T19 / Issue `#20`）将在各自独立票据中交付并联合验收。

## 复现命令

```bash
uv run --locked ruff check .
uv run --locked pytest -v tests/test_persistent_kernel_cli.py
uv run --locked pytest
```
