# v0.1 T01 跨平台安装与诊断冒烟记录

对应 Issue `#2`（验收 A1 接入前置、A9 跨平台）。本记录仅覆盖无硬件安装、初始化与环境诊断冒烟，不替代真实 MCU 联调验收。

## 覆盖矩阵

| 平台 | 执行环境 | 状态 | 产物 / 说明 |
| --- | --- | --- | --- |
| Linux | `Linux-7.3.9-arch1-1-x86_64-with-glibc2.44` / Python 3.12.12 / `uv 0.13.13` | 已通过（无硬件） | `docs/evidence/t01-smoke-linux.json`；`ruff check .`、`pytest`（16 passed）及冒烟脚本均通过 |
| Windows | GitHub Actions `windows-latest`（或本地 Windows 主机） | 待运行回填 | 当前开发主机为 Linux，未伪造 Windows 结果；推送分支后由 `.github/workflows/ci.yml` 自动运行并上传 `t01-smoke-windows-latest` 产物 |

## 复现命令（Linux / Windows 通用）

```bash
uv sync --locked
uv run --locked ruff check .
uv run --locked pytest
uv run --locked python scripts/smoke_install_and_doctor.py --output docs/evidence/t01-smoke-windows.json
```
