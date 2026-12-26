# v0.1 T14 持久化 Kernel 后端与跨进程 CLI 验证记录

对应 Issue `#15`（验收 `A4`：人工接管中的工程后端启停、跨终端变量持久化、跨工程隔离、前台计算中断与 Kernel 重置）。

## 已验证范围（Linux 本地真实跨进程 CLI 实测）

- 执行平台：`Linux-7.3.9-arch1-1-x86_64-with-glibc2.44`
- 运行环境：Python `3.12.12`、`ipykernel 7.4.0`、`jupyter-client 8.10.0`、`uv` 锁定环境
- 测试入口：`tests/test_persistent_kernel_cli.py`（全部通过独立 `emberlab` 子进程与 `/tmp` 隔离测试工程执行，非进程内 mock 替代）

| 验收条目 | 真实 CLI 实测覆盖内容 | 结果 |
| --- | --- | --- |
| CLI 手动启停与状态查询 | `emberlab status`、`emberlab start`（含重复启动幂等复用、并发启动单实例锁）、`emberlab stop`（含幂等停机与状态文件清理）、`emberlab doctor` 兼容性 | 已通过（Linux） |
| 跨终端断开重连与变量复用 | 终端 A 通过 `emberlab connect` REPL 定义变量、函数与导入模块并 `:quit` 断开，终端 B/C 新子进程通过 `emberlab connect -c` 及 `-c -` 复读原变量与函数，异常后上下文保留 | 已通过（Linux） |
| 跨工程隔离与授权/凭据边界 | 双工程并行启动验证独立 PID / Kernel PID / 端口 / Bearer Token、变量互不可见、跨工程 `X-EmberLab-Workspace`（403）与错 Token（401）拒绝、未初始化目录拦截、符号链接/篡改/陈旧 `backend.json` 拦截或恢复、输出与日志不泄露 Token、不写入 `$HOME/.ipython` 等用户目录 | 已通过（Linux） |
| 前台计算中断与状态说明 | 进程 A 运行长计算，进程 B 查询 `status=busy` 后执行 `emberlab interrupt`，进程 A 以退出码 130 与 `KeyboardInterrupt` 终止，中断前变量保留并明确说明影响范围；空闲中断安全返回 | 已通过（Linux） |
| Kernel 重置与崩溃恢复 | `emberlab restart` 递增代次并替换 Kernel PID、清空旧交互变量、保留工程后端并明确说明影响范围；覆盖 `busy` 态重置与 Kernel 进程崩溃（`dead`）后重置恢复 | 已通过（Linux） |

## 明确列出的未验证证据

以下项目尚未在本次本地执行中实测，不以模拟或 Linux 结果代替：

1. **Windows 跨平台真实子进程运行**：本开发主机为 Linux，Windows 下的分离后台进程启动（`DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`）、Win32 进程存活检测与 `interrupt_kernel` 事件中断需由 GitHub Actions `.github/workflows/ci.yml` 的 `windows-latest` 作业实跑验证。
2. **真实 MCU 硬件与上游 EmberProbe 联调**：本票严格限定在隔离无硬件测试工程内，未触及真实设备、真实凭据或现有用户服务；在线采样与上游联调不在 T14 范围。
3. **A4 其余后续票据能力**：正式脚本提交与运行快照固化（T15 / Issue `#16`）、并行后台任务管理（T16 / Issue `#17`）及 EmberProbe MCP 接入（T19 / Issue `#20`）将在各自独立票据中交付并联合验收。

## 复现命令

```bash
uv run --locked ruff check .
uv run --locked pytest -v tests/test_persistent_kernel_cli.py
uv run --locked pytest
```
