"""复用现有 EmberProbe MCP/Bridge 提交 Lab 计算、按需启动、隔离与降级测试（T19）。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

import emberlab
from emberlab.kernel_backend import backend_state_path, runtime_dir_path, stop_backend
from emberlab.mcp_bridge import (
    BRIDGE_METHOD_TO_MCP_TOOL,
    MCP_LAB_TOOL_CATALOG,
    MCP_TOOL_TO_BRIDGE_METHOD,
    PROPOSED_COMPUTE_BRIDGE_METHODS,
    EmberProbeMcpLabClient,
    dispatch_lab_bridge_call,
    evaluate_compute_bridge_capabilities,
    load_mcp_compute_contract_bundle,
)


def _emberlab_exe() -> Path:
    """定位当前虚拟环境安装的 emberlab 可执行文件。"""
    scripts_dir = Path(sys.executable).parent
    name = "emberlab.exe" if os.name == "nt" else "emberlab"
    return scripts_dir / name


def _cli_env() -> dict[str, str]:
    """构造强制 UTF-8 编解码的子进程环境变量。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run_cli(
    *args: str,
    cwd: Path,
    timeout: float = 45.0,
) -> subprocess.CompletedProcess[str]:
    """以独立子进程运行 emberlab CLI 并采集输出。"""
    return subprocess.run(
        [str(_emberlab_exe()), *args],
        cwd=cwd,
        env=_cli_env(),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _dir_hashes(root: Path) -> dict[str, str]:
    """计算目录下所有普通文件的 SHA-256 映射，用于验证旧运行快照零改动。"""
    result: dict[str, str] = {}
    for item in sorted(root.rglob("*")):
        if item.is_file():
            digest = hashlib.sha256(item.read_bytes()).hexdigest()
            result[item.relative_to(root).as_posix()] = digest
    return result


class _LoopbackEmberProbeBridge(ThreadingHTTPServer):
    """复现现有 EmberProbe Agent Bridge 协议与 Lab 转发路由的本地 127.0.0.1 测试服务端。"""

    daemon_threads = True

    def __init__(
        self,
        *,
        workspace: Path,
        instance_id: str,
        lab_installed: bool = True,
        trusted: bool = True,
        expose_compute_methods: bool = True,
    ) -> None:
        self.workspace = workspace.resolve()
        self.instance_id = instance_id
        self.token = secrets.token_hex(24)
        self.lab_installed = lab_installed
        self.trusted = trusted
        self.expose_compute_methods = expose_compute_methods
        self.audit_log: list[dict[str, str]] = []
        super().__init__(("127.0.0.1", 0), _LoopbackBridgeHandler)
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        """返回实际绑定的本地回环端口。"""
        return int(self.server_address[1])

    @property
    def endpoint(self) -> str:
        """返回 Bridge /v1/call 地址。"""
        return f"http://127.0.0.1:{self.port}/v1/call"

    def write_registry_entry(self, registry_dir: Path) -> Path:
        """按上游 agent-bridges 注册表格式写入当前测试实例描述文件。"""
        registry_dir.mkdir(parents=True, exist_ok=True)
        entry_path = registry_dir / f"{self.instance_id}.json"
        record = {
            "protocol": 2,
            "minClientProtocol": 1,
            "host": "127.0.0.1",
            "port": self.port,
            "token": self.token,
            "pid": os.getpid(),
            "instanceId": self.instance_id,
            "hostApp": "T19-Pytest-Loopback",
            "extensionVersion": "0.9.7",
            "primaryWorkspace": str(self.workspace),
            "workspaceFolders": [str(self.workspace)],
            "startedAt": "2026-12-26T00:00:00Z",
        }
        entry_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        return entry_path

    def close_bridge(self) -> None:
        """停止本地回环服务线程并释放监听端口。"""
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5.0)


def _forward_to_lab_cli(workspace: Path, method: str, params: dict[str, Any]) -> dict[str, Any]:
    """模拟上游 LabComputeService：无 shell 调用 emberlab mcp-dispatch 转发单次请求。"""
    cmd = [
        str(_emberlab_exe()),
        "mcp-dispatch",
        "--workspace",
        str(workspace),
        "--method",
        method,
    ]
    proc = subprocess.run(
        cmd,
        cwd=workspace,
        env=_cli_env(),
        input=json.dumps(params, ensure_ascii=False),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=90.0,
        check=False,
    )
    if not proc.stdout.strip():
        return {
            "ok": False,
            "error": {"code": "LAB_BRIDGE_FAILED", "message": proc.stderr.strip() or "无响应"},
        }
    return dict(json.loads(proc.stdout))


class _LoopbackBridgeHandler(BaseHTTPRequestHandler):
    """处理 /v1/call 请求并复现上游鉴权、信任、退役通道与 Lab 计算转发行为。"""

    server: _LoopbackEmberProbeBridge

    def log_message(self, format: str, *args: object) -> None:
        """静默默认访问日志，防止泄露凭据或干扰测试输出。"""
        return

    def _send(self, status: int, payload: dict[str, object]) -> None:
        """编码并发送 JSON 响应。"""
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _handle_upstream_method(self, method: str) -> dict[str, object] | None:
        """处理上游既有基础方法（验证未安装 Lab 时上游仍可用）。"""
        if method == "config.get":
            return {"backend": "openocd", "workspace": str(self.server.workspace)}
        if method == "variables.list":
            return {"items": [{"name": "motor_speed", "type": "f32"}], "total": 1}
        if method == "sampling.status":
            return {"running": False, "frequencyHz": 100}
        return None

    def _handle_lab_method(self, method: str, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """将 lab.* 计算方法转发至已安装的 emberlab，或优雅返回 LAB_NOT_INSTALLED。"""
        if not self.server.lab_installed:
            return (
                HTTPStatus.BAD_REQUEST,
                {
                    "ok": False,
                    "error": {
                        "code": "LAB_NOT_INSTALLED",
                        "message": (
                            "当前环境未安装 emberprobe-lab，"
                            "上游调试与采样工具仍可正常使用。"
                        ),
                        "details": {"upstreamAvailable": True},
                    },
                },
            )
        envelope = _forward_to_lab_cli(self.server.workspace, method, params)
        if envelope.get("ok") is True:
            return (HTTPStatus.OK, {"ok": True, "result": envelope["result"]})
        return (HTTPStatus.BAD_REQUEST, {"ok": False, "error": envelope["error"]})

    def _dispatch_rpc(self, method: str, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """按上游 AgentService 语义校验信任、退役通道与方法路由。"""
        if not self.server.trusted:
            return (
                HTTPStatus.BAD_REQUEST,
                {
                    "ok": False,
                    "error": {"code": "WORKSPACE_UNTRUSTED", "message": "工作区未受信任"},
                },
            )
        channel = str(self.headers.get("X-EmberProbe-Channel", "")).lower()
        if channel == "skill":
            return (
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": {"code": "AGENT_SKILLS_RETIRED", "message": "已退役"}},
            )
        base_methods = ["config.get", "variables.list", "sampling.status"]
        all_methods = (
            base_methods + list(PROPOSED_COMPUTE_BRIDGE_METHODS)
            if self.server.expose_compute_methods
            else base_methods
        )
        if method == "capabilities":
            return (
                HTTPStatus.OK,
                {
                    "ok": True,
                    "result": {
                        "protocol": 2,
                        "minClientProtocol": 1,
                        "instanceId": self.server.instance_id,
                        "methods": all_methods,
                    },
                },
            )
        upstream_res = self._handle_upstream_method(method)
        if upstream_res is not None:
            return (HTTPStatus.OK, {"ok": True, "result": upstream_res})
        if self.server.expose_compute_methods and method in PROPOSED_COMPUTE_BRIDGE_METHODS:
            return self._handle_lab_method(method, params)
        return (
            HTTPStatus.BAD_REQUEST,
            {"ok": False, "error": {"code": "METHOD_NOT_FOUND", "message": f"未知方法：{method}"}},
        )

    def do_POST(self) -> None:  # noqa: N802
        """处理 /v1/call POST 鉴权与路由分发。"""
        if self.path != "/v1/call":
            self._send(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"code": "NOT_FOUND"}})
            return
        if self.headers.get("Authorization") != f"Bearer {self.server.token}":
            self._send(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": {"code": "UNAUTHORIZED", "message": "无效令牌"}},
            )
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        method = str(body.get("method") or "")
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        status, resp = self._dispatch_rpc(method, params)
        code = "OK" if resp.get("ok") else str((resp.get("error") or {}).get("code", "ERROR"))
        self.server.audit_log.append({"method": method, "code": code})
        self._send(status, resp)


@pytest.fixture
def managed_resources() -> Iterator[tuple[list[Path], list[_LoopbackEmberProbeBridge]]]:
    """统一登记并回收测试启动的隔离工程后端与回环 Bridge，避免残留进程。"""
    workspaces: list[Path] = []
    bridges: list[_LoopbackEmberProbeBridge] = []
    yield (workspaces, bridges)
    for ws in workspaces:
        with contextlib.suppress(Exception):
            stop_backend(ws, timeout_s=8.0)
    for bridge in bridges:
        with contextlib.suppress(Exception):
            bridge.close_bridge()


def _init_project(base: Path, name: str, tracked: list[Path]) -> Path:
    """在临时目录中初始化隔离授权工程并加入自动清理列表。"""
    ws = base / name
    ws.mkdir(parents=True, exist_ok=True)
    emberlab.init_project(ws)
    tracked.append(ws)
    return ws


def test_mcp_compute_contract_catalog_and_capability_detection() -> None:
    """验证跨语言契约清单与 Python 工具目录、基线 48c61bce 能力评估完全一致。"""
    bundle = load_mcp_compute_contract_bundle()
    manifest = bundle["manifest"]
    assert manifest["contract_id"] == "emberprobe-mcp-compute-contract-v1"
    assert manifest["upstream_baseline"]["no_standalone_mcp_server"] is True

    manifest_tools = manifest["proposed_extension"]["tools"]
    assert len(manifest_tools) == len(MCP_LAB_TOOL_CATALOG) == 7
    for entry, spec in zip(manifest_tools, MCP_LAB_TOOL_CATALOG, strict=True):
        assert entry["mcp_tool"] == spec.name
        assert entry["bridge_method"] == spec.bridge_method
        assert entry["read_only"] is spec.read_only
        assert entry["idempotent"] is spec.idempotent
        assert entry["repeatable_state_call"] is spec.repeatable_state_call
        assert tuple(entry["allowed_params"]) == spec.allowed_params
        assert MCP_TOOL_TO_BRIDGE_METHOD[spec.name] == spec.bridge_method
        assert BRIDGE_METHOD_TO_MCP_TOOL[spec.bridge_method] == spec.name

    # 基线 48c61bce 缺少全部 7 个计算转发方法，但上游方法可用。
    legacy_cap = evaluate_compute_bridge_capabilities(
        {
            "ok": True,
            "result": {
                "protocol": 2,
                "methods": ["config.get", "variables.list", "sampling.status"],
            },
        }
    )
    assert legacy_cap.compute_supported is False
    assert legacy_cap.upstream_methods_available is True
    assert legacy_cap.missing_compute_methods == PROPOSED_COMPUTE_BRIDGE_METHODS

    full_cap = evaluate_compute_bridge_capabilities(
        {
            "ok": True,
            "result": {
                "protocol": 2,
                "methods": ["config.get", "variables.list", *PROPOSED_COMPUTE_BRIDGE_METHODS],
            },
        }
    )
    assert full_cap.compute_supported is True
    assert full_cap.missing_compute_methods == ()


def test_mcp_on_demand_start_snippet_script_artifacts_error_and_human_takeover(
    tmp_path: Path,
    managed_resources: tuple[list[Path], list[_LoopbackEmberProbeBridge]],
) -> None:
    """经现有 Bridge 按需启动 Lab、提交片段脚本、取回产物与错误，并与人工 CLI 共享内核。"""
    workspaces, bridges = managed_resources
    ws = _init_project(tmp_path, "proj_mcp_a3_a4", workspaces)
    registry_dir = tmp_path / "registry"

    bridge = _LoopbackEmberProbeBridge(
        workspace=ws,
        instance_id="48c61bce000000000000000000001901",
    )
    bridges.append(bridge)
    bridge.write_registry_entry(registry_dir)

    with EmberProbeMcpLabClient.from_workspace(
        ws,
        env={"EMBERPROBE_BRIDGE_REGISTRY": str(registry_dir)},
        registry_dir=registry_dir,
    ) as client:
        cap = client.probe_compute_capability()
        assert cap.compute_supported is True

        # 1. 启动前 lab_status 只读返回 stopped 且不自动启动后端。
        st0 = client.lab_status()
        assert st0["running"] is False
        assert st0["state"] == "stopped"
        assert st0["on_demand_available"] is True
        assert not backend_state_path(ws).exists()

        # 2. 显式禁用 autoStart 时拒绝执行且仍不启动后端。
        with pytest.raises(emberlab.BackendOperationError) as no_auto_exc:
            client.lab_execute(code="x = 1", auto_start=False)
        assert no_auto_exc.value.code == "BACKEND_NOT_RUNNING"
        assert not backend_state_path(ws).exists()

        # 3. 首次提交临时代码片段：自动按需启动 Lab 并返回可追踪 ID、摘要与产物路径。
        snip = client.lab_execute(
            code="mcp_scale = 2.5\nprint('hello_from_mcp')\nmcp_scale * 4",
            experiment_name="mcp-snippet",
        )
        assert snip["auto_started"] is True
        assert snip["mode"] == "snippet"
        assert snip["status"] == "completed"
        assert snip["run_id"].startswith("run-")
        assert snip["execution_id"].startswith("exec-")
        assert snip["result_text"] == "10.0"
        assert snip["stdout_preview"].strip() == "hello_from_mcp"
        assert snip["error"] is None
        assert snip["artifacts"]["code_snapshot_file"] == "snapshot/code.py"
        assert bridge.token not in json.dumps(snip, ensure_ascii=False)

        # 4. 提交正式脚本 + 录制数据 + 配置 + 图表，复用同一持久 Kernel。
        rec_copy = ws / "emberlab" / "recorded_temp.json"
        shutil.copyfile(emberlab.sample_recording_path(), rec_copy)
        script_file = ws / "emberlab" / "scripts" / "analyze_mcp.py"
        script_file.write_text(
            "import matplotlib.pyplot as plt\n"
            "assert 'mcp_scale' in globals()\n"
            "ds = emberlab_ctx.load_recording()\n"
            "scaled_out = mcp_scale * float(emberlab_ctx.config['mult'])\n"
            "fig, ax = plt.subplots()\n"
            "ax.plot([0, 1, 2], [0, scaled_out, scaled_out * 2])\n"
            "emberlab_ctx.save_figure(fig, 'mcp_plot.png', title='MCP Plot')\n"
            "emberlab_ctx.record_result({'scaled_out': scaled_out, 'dataset_id': ds.dataset_id})\n"
            "print('script_v1_ok')\n",
            encoding="utf-8",
        )
        run_v1 = client.lab_execute(
            script_path="emberlab/scripts/analyze_mcp.py",
            input_path="emberlab/recorded_temp.json",
            config={"mult": 3.0},
            experiment_name="mcp-script-v1",
        )
        assert run_v1["auto_started"] is False
        assert run_v1["mode"] == "script"
        assert run_v1["status"] == "completed"
        assert run_v1["custom_result"]["scaled_out"] == 7.5
        assert run_v1["input"]["present"] is True
        assert run_v1["input"]["sample_count"] > 0
        assert run_v1["artifacts"]["input_parquet_file"] == "input/data.parquet"
        assert len(run_v1["artifacts"]["figures"]) == 1
        assert run_v1["artifacts"]["figures"][0]["path"] == "figures/mcp_plot.png"

        run_v1_dir = Path(run_v1["artifacts"]["run_dir"])
        v1_hashes_before = _dir_hashes(run_v1_dir)

        # A4 人工无 AI 接管：CLI connect 复用同一持久化 Kernel 变量，runs 可读同一次运行。
        human_conn = _run_cli(
            "connect",
            str(ws),
            "-c",
            "print(f'human_sees={scaled_out:.1f}')",
            "--json",
            cwd=ws,
        )
        assert human_conn.returncode == 0, human_conn.stderr
        assert json.loads(human_conn.stdout)["stdout"].strip() == "human_sees=7.5"

        human_runs = _run_cli("runs", str(ws), "--run-id", run_v1["run_id"], "--json", cwd=ws)
        assert human_runs.returncode == 0, human_runs.stderr
        assert json.loads(human_runs.stdout)["run_id"] == run_v1["run_id"]

        # 原地修改脚本再执行：旧运行 V1 快照 SHA-256 零变动。
        script_file.write_text("print('script_v2_edited')\n", encoding="utf-8")
        run_v2 = client.lab_execute(
            script_path="emberlab/scripts/analyze_mcp.py",
            experiment_name="mcp-script-v2",
        )
        assert run_v2["status"] == "completed"
        assert run_v2["stdout_preview"].strip() == "script_v2_edited"
        assert _dir_hashes(run_v1_dir) == v1_hashes_before

        # 5. 超大标准输出预览截断，同时完整日志固化在 logs/stdout.txt。
        big_out = client.lab_execute(
            code="print('A' * 6000)",
            max_preview_chars=512,
            experiment_name="mcp-large-stdout",
        )
        assert big_out["stdout_truncated"] is True
        assert big_out["output_truncated"] is True
        assert len(big_out["stdout_preview"]) < 650
        stdout_log = Path(big_out["artifacts"]["run_dir"]) / big_out["artifacts"]["stdout_file"]
        full_stdout = stdout_log.read_text(encoding="utf-8")
        assert len(full_stdout.strip()) == 6000

        # 6. 执行报错返回可追踪 run_id、产物引用与结构化异常。
        err_run = client.lab_execute(
            code="print('before_zero_div')\n1 / 0\n",
            experiment_name="mcp-runtime-error",
        )
        assert err_run["status"] == "failed"
        assert err_run["run_id"].startswith("run-")
        assert err_run["execution_id"].startswith("exec-")
        assert err_run["error"]["ename"] == "ZeroDivisionError"
        assert len(err_run["error"]["traceback"]) >= 1

        # 7. 停止后端后，lab_results 仍可离线只读查询列表与单条详情（不重启后端、不执行代码）。
        stop_res = client.lab_stop()
        assert stop_res["state"] == "stopped"

        listed = client.lab_results(limit=10)
        assert listed["total_count"] == 5
        assert listed["returned_count"] == 5

        detail = client.lab_results(run_id=err_run["run_id"])
        assert detail["run_id"] == err_run["run_id"]
        assert detail["error"]["ename"] == "ZeroDivisionError"
        assert client.lab_status()["running"] is False


def _wait_kernel_busy(client: EmberProbeMcpLabClient, *, timeout_s: float = 15.0) -> None:
    """轮询等待指定工程持久化 Kernel 进入 busy 状态。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if client.lab_status()["kernel_state"] == "busy":
            return
        time.sleep(0.08)
    raise AssertionError("等待目标工程 Kernel 进入 busy 状态超时")


def test_mcp_interrupt_restart_stop_isolated_to_selected_project(
    tmp_path: Path,
    managed_resources: tuple[list[Path], list[_LoopbackEmberProbeBridge]],
) -> None:
    """双工程并行时，中断、重置与关闭仅影响选中工程，另一工程内核、变量与运行态不受干扰。"""
    workspaces, bridges = managed_resources
    ws_a = _init_project(tmp_path, "proj_iso_alpha", workspaces)
    ws_b = _init_project(tmp_path, "proj_iso_beta", workspaces)
    registry_dir = tmp_path / "registry_iso"

    bridge_a = _LoopbackEmberProbeBridge(
        workspace=ws_a,
        instance_id="48c61bce00000000000000000000190a",
    )
    bridge_b = _LoopbackEmberProbeBridge(
        workspace=ws_b,
        instance_id="48c61bce00000000000000000000190b",
    )
    bridges.extend([bridge_a, bridge_b])
    bridge_a.write_registry_entry(registry_dir)
    bridge_b.write_registry_entry(registry_dir)

    env = {"EMBERPROBE_BRIDGE_REGISTRY": str(registry_dir)}
    with (
        EmberProbeMcpLabClient.from_workspace(ws_a, env=env, registry_dir=registry_dir) as client_a,
        EmberProbeMcpLabClient.from_workspace(ws_b, env=env, registry_dir=registry_dir) as client_b,
    ):
        st_a = client_a.lab_start()
        st_b = client_b.lab_start()
        assert st_a["backend_id"] != st_b["backend_id"]
        assert st_a["kernel_pid"] != st_b["kernel_pid"]

        client_a.lab_execute(code="alpha_val = 'ALPHA_42'")
        client_b.lab_execute(code="beta_val = 'BETA_99'")

        # 工程 A 启动长计算，进入 busy 后仅中断工程 A。
        box: dict[str, Any] = {}

        def _sleep_in_a() -> None:
            box["result"] = client_a.lab_execute(
                code="import time\ntime.sleep(30)\n",
                timeout_seconds=30.0,
            )

        worker = threading.Thread(target=_sleep_in_a, daemon=True)
        worker.start()

        _wait_kernel_busy(client_a)
        assert client_b.lab_status()["kernel_state"] == "idle"

        intr_a = client_a.lab_interrupt()
        assert intr_a["interrupted"] is True
        assert intr_a["namespace_preserved"] is True
        worker.join(timeout=15.0)
        assert box["result"]["status"] == "interrupted"

        # 中断后工程 A 交互变量保留，工程 B 丝毫未受影响。
        assert client_a.lab_execute(code="alpha_val")["result_text"] == "'ALPHA_42'"
        assert client_b.lab_execute(code="beta_val")["result_text"] == "'BETA_99'"

        # 重置工程 A Kernel：仅清空工程 A 变量并递增代次，工程 B 代次/PID/变量全不变。
        rst_a = client_a.lab_restart()
        assert rst_a["kernel_generation"] == 2
        assert rst_a["namespace_cleared"] is True
        assert client_a.lab_execute(code="'alpha_val' in globals()")["result_text"] == "False"

        st_b_after_rst = client_b.lab_status()
        assert st_b_after_rst["kernel_generation"] == 1
        assert st_b_after_rst["kernel_pid"] == st_b["kernel_pid"]
        assert client_b.lab_execute(code="beta_val")["result_text"] == "'BETA_99'"

        # 关闭工程 A 后端：仅工程 A 停止，工程 B 仍在线可执行。
        stop_a = client_a.lab_stop()
        assert stop_a["state"] == "stopped"
        assert client_a.lab_status()["running"] is False
        assert not backend_state_path(ws_a).exists()

        st_b_after_stop = client_b.lab_status()
        assert st_b_after_stop["running"] is True
        assert st_b_after_stop["kernel_pid"] == st_b["kernel_pid"]
        assert client_b.lab_execute(code="beta_val + '_ALIVE'")["result_text"] == "'BETA_99_ALIVE'"


def test_mcp_security_boundaries_and_upstream_works_without_lab(
    tmp_path: Path,
    managed_resources: tuple[list[Path], list[_LoopbackEmberProbeBridge]],
) -> None:
    """验证授权/越界/参数边界拦截，以及未安装 Lab 时上游既有能力仍正常可用。"""
    workspaces, bridges = managed_resources
    ws = _init_project(tmp_path, "proj_sec_boundary", workspaces)
    uninit = tmp_path / "proj_uninitialized"
    uninit.mkdir()
    outside_script = tmp_path / "outside.py"
    outside_script.write_text("print('nope')\n", encoding="utf-8")

    # 1. 未授权目录拒绝状态查询、启动与按需执行，且绝不创建 emberlab 目录。
    for method, params in (
        ("lab.status", {}),
        ("lab.start", {}),
        ("lab.execute", {"code": "x = 1", "autoStart": True}),
    ):
        resp = dispatch_lab_bridge_call(uninit, method, params)
        assert resp.ok is False and resp.error is not None
        assert resp.error.code == "PROJECT_NOT_AUTHORIZED"
    assert not (uninit / "emberlab").exists()

    # 2. 参数注入与越界脚本/输入拦截（均在按需启动前被拒绝）。
    ws_override_err = dispatch_lab_bridge_call(ws, "lab.status", {"workspace": str(uninit)}).error
    assert ws_override_err is not None and ws_override_err.code == "INVALID_PARAMS"
    assert dispatch_lab_bridge_call(ws, "lab.execute", {}).error.code == "INVALID_PARAMS"
    assert (
        dispatch_lab_bridge_call(ws, "lab.execute", {"code": "1", "scriptPath": "a.py"}).error.code
        == "INVALID_PARAMS"
    )
    assert (
        dispatch_lab_bridge_call(ws, "lab.execute", {"scriptPath": str(outside_script)}).error.code
        == "SCRIPT_OUT_OF_WORKSPACE"
    )
    assert (
        dispatch_lab_bridge_call(
            ws,
            "lab.execute",
            {"code": "1", "inputPath": str(outside_script)},
        ).error.code
        == "INPUT_OUT_OF_WORKSPACE"
    )
    assert (
        dispatch_lab_bridge_call(
            ws,
            "lab.execute",
            {"scriptPath": str(runtime_dir_path(ws) / "backend.json")},
        ).error.code
        == "SCRIPT_PATH_FORBIDDEN"
    )
    bad_run_err = dispatch_lab_bridge_call(ws, "lab.results", {"runId": "../bad"}).error
    assert bad_run_err is not None and bad_run_err.code == "INVALID_PARAMS"
    assert (
        dispatch_lab_bridge_call(ws, "lab.results", {"runId": "run-does-not-exist"}).error.code
        == "RUN_NOT_FOUND"
    )
    assert not backend_state_path(ws).exists()

    # 3. 鉴权、非受信任工作区、退役 skill 通道与未安装 Lab 时上游能力可用性。
    no_lab_bridge = _LoopbackEmberProbeBridge(
        workspace=ws,
        instance_id="48c61bce00000000000000000000190f",
        lab_installed=False,
    )
    bridges.append(no_lab_bridge)

    with httpx.Client(trust_env=False, timeout=10.0) as http_client:
        r_unauth = http_client.post(
            no_lab_bridge.endpoint,
            headers={"Authorization": "Bearer wrong-token", "X-EmberProbe-Channel": "mcp"},
            json={"method": "lab.status", "params": {}},
        )
        assert r_unauth.status_code == 401 and r_unauth.json()["error"]["code"] == "UNAUTHORIZED"

        r_skill = http_client.post(
            no_lab_bridge.endpoint,
            headers={
                "Authorization": f"Bearer {no_lab_bridge.token}",
                "X-EmberProbe-Channel": "skill",
            },
            json={"method": "lab.status", "params": {}},
        )
        assert r_skill.status_code == 400
        assert r_skill.json()["error"]["code"] == "AGENT_SKILLS_RETIRED"

        no_lab_bridge.trusted = False
        mcp_headers = {
            "Authorization": f"Bearer {no_lab_bridge.token}",
            "X-EmberProbe-Channel": "mcp",
        }
        r_untrusted = http_client.post(
            no_lab_bridge.endpoint,
            headers=mcp_headers,
            json={"method": "lab.status", "params": {}},
        )
        no_lab_bridge.trusted = True
        assert r_untrusted.status_code == 400
        assert r_untrusted.json()["error"]["code"] == "WORKSPACE_UNTRUSTED"

        # 未安装 Lab：lab.status 报 LAB_NOT_INSTALLED，上游调试与采样接口仍正常可用。
        headers = mcp_headers
        r_missing = http_client.post(
            no_lab_bridge.endpoint,
            headers=headers,
            json={"method": "lab.status", "params": {}},
        )
        assert r_missing.status_code == 400
        assert r_missing.json()["error"]["code"] == "LAB_NOT_INSTALLED"
        assert r_missing.json()["error"]["details"]["upstreamAvailable"] is True

        for upstream_method in ("capabilities", "config.get", "variables.list", "sampling.status"):
            r_up = http_client.post(
                no_lab_bridge.endpoint,
                headers=headers,
                json={"method": upstream_method, "params": {}},
            )
            assert r_up.status_code == 200 and r_up.json()["ok"] is True


def _assert_expected_subset(actual: Any, expected: Any, *, case_id: str, path: str = "") -> None:
    """递归校验响应字典满足契约夹具声明的全部预期字段（含嵌套对象如 error.ename）。"""
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f"{case_id} {path} 期望对象，实际 {actual!r}"
        for key, exp_val in expected.items():
            sub_path = f"{path}.{key}" if path else key
            assert key in actual, f"{case_id} 缺少预期字段 {sub_path}"
            _assert_expected_subset(actual[key], exp_val, case_id=case_id, path=sub_path)
        return
    assert actual == expected, f"{case_id} 字段 {path} 不匹配：期望 {expected!r}，实际 {actual!r}"


def _prepare_contract_case_workspace(ws: Path) -> None:
    """在授权测试工程内准备契约夹具所需的脚本与录制数据副本。"""
    rec_dest = ws / "emberlab" / "recorded_temp.json"
    shutil.copyfile(emberlab.sample_recording_path(), rec_dest)
    script_dest = ws / "emberlab" / "scripts" / "analyze.py"
    script_dest.write_text(
        "ds = emberlab_ctx.load_recording()\n"
        "scale = float(emberlab_ctx.config.get('scale', 1.0))\n"
        "emberlab_ctx.record_result({'dataset_id': ds.dataset_id, 'scale': scale})\n"
        "print(f'contract_script_ok={scale:.1f}')\n",
        encoding="utf-8",
    )


def _select_case_bridge(
    case: dict[str, Any],
    *,
    auth_bridge: _LoopbackEmberProbeBridge,
    uninit_bridge: _LoopbackEmberProbeBridge,
    no_lab_bridge: _LoopbackEmberProbeBridge,
) -> _LoopbackEmberProbeBridge:
    """按契约样例场景选择对应的本地回环 Bridge 实例。"""
    if case.get("lab_installed") is False:
        return no_lab_bridge
    if case["id"] == "reject_uninitialized_project":
        return uninit_bridge
    return auth_bridge


def _verify_single_contract_case(
    http_client: httpx.Client,
    case: dict[str, Any],
    bridge: _LoopbackEmberProbeBridge,
) -> None:
    """经本地回环 Bridge 实际执行单条契约夹具并断言响应与上游回退契约。"""
    case_id = str(case["id"])
    assert MCP_TOOL_TO_BRIDGE_METHOD[case["mcp_tool"]] == case["bridge_method"]
    headers = {"Authorization": f"Bearer {bridge.token}", "X-EmberProbe-Channel": "mcp"}
    resp = http_client.post(
        bridge.endpoint,
        headers=headers,
        json={"method": case["bridge_method"], "params": case["params"]},
    )
    body = resp.json()
    assert body.get("ok") is case["expected_ok"], f"{case_id} ok 状态不符：{body}"
    if case["expected_ok"]:
        _assert_expected_subset(body["result"], case.get("expected_fields", {}), case_id=case_id)
        return

    assert body["error"]["code"] == case["expected_error_code"], f"{case_id} 错误码不符：{body}"
    for upstream_method in case.get("upstream_methods_must_remain_ok", []):
        r_up = http_client.post(
            bridge.endpoint,
            headers=headers,
            json={"method": upstream_method, "params": {}},
        )
        assert r_up.status_code == 200 and r_up.json()["ok"] is True


def test_mcp_compute_contract_cases_executed_end_to_end(
    tmp_path: Path,
    managed_resources: tuple[list[Path], list[_LoopbackEmberProbeBridge]],
) -> None:
    """逐例执行 compute_contract_cases.json 全部共享契约样例，防止夹具与实现静默漂移。"""
    workspaces, bridges = managed_resources
    ws_auth = _init_project(tmp_path, "proj_contract_auth", workspaces)
    _prepare_contract_case_workspace(ws_auth)
    ws_uninit = tmp_path / "proj_contract_uninit"
    ws_uninit.mkdir()

    auth_bridge = _LoopbackEmberProbeBridge(
        workspace=ws_auth,
        instance_id="48c61bce0000000000000000000019c1",
    )
    uninit_bridge = _LoopbackEmberProbeBridge(
        workspace=ws_uninit,
        instance_id="48c61bce0000000000000000000019c2",
    )
    no_lab_bridge = _LoopbackEmberProbeBridge(
        workspace=ws_auth,
        instance_id="48c61bce0000000000000000000019c3",
        lab_installed=False,
    )
    bridges.extend([auth_bridge, uninit_bridge, no_lab_bridge])

    cases = load_mcp_compute_contract_bundle()["cases"]["cases"]
    assert len(cases) >= 9
    with httpx.Client(trust_env=False, timeout=90.0) as http_client:
        for case in cases:
            target = _select_case_bridge(
                case,
                auth_bridge=auth_bridge,
                uninit_bridge=uninit_bridge,
                no_lab_bridge=no_lab_bridge,
            )
            _verify_single_contract_case(http_client, case, target)
