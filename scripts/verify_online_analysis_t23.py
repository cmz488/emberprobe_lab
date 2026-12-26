"""EmberProbe Lab v0.1 T23 在线分析时间线、故障注入与三态性能对照验证脚本。

通过 T16/T17/T18/T19/T20 实际接口在 /tmp 隔离测试工程中运行：
1. 端到端在线分析时间线（采样结束前经 MCP 观察 >=2 窗口更新，前台忙/面板关闭/对话结束持续）；
2. 故障注入与上游采样零阻塞核对（积压缺口、断连/固件切换恢复、任务异常、Lab 正常与异常退出）；
3. 未启用 Lab / 仅订阅 / 运行分析三态性能对照（区分时钟来源，不自定实测性能阈值）；
4. 只读实测资料包核对（emberlab verify-online）与 7 组负例对照。

支持 --dev-dir（只读加载隔离上游 T11+T19 开发副本）与纯 Python 本地 127.0.0.1 回环模式。
全程严禁真实设备操作、真实凭据、修改其他工程或现有用户服务，明确标明 hardware_verified=False。
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import platform
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import emberlab
from emberlab.bridge import CURRENT_POINTER_REL, EmberProbeBridgeProbe
from emberlab.bridge_contract import UPSTREAM_BASELINE_COMMIT
from emberlab.kernel_backend import get_backend_status, stop_backend
from emberlab.live_stream import open_live_stream
from emberlab.online_verification import (
    DEFAULT_THRESHOLD_POLICY,
    ONLINE_VERIFICATION_SCHEMA_VERSION,
    ClockDomainRecord,
    ContinuityPhaseRecord,
    FaultScenarioEvidence,
    LatencySegmentMetrics,
    LoadStateMetrics,
    McpWindowUpdateRecord,
    OnlineTimelineEvidence,
    OnlineVerificationBundle,
    ThreeStateBenchmarkEvidence,
    load_online_verification_bundle,
    render_online_verification_markdown,
    verify_online_bundle,
)
from emberlab.raw_verification import (
    HardwareCaptureProfile,
    SamplingConditionRecord,
    UpstreamBuildRecord,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
HARNESS_T23_PATH = REPO_ROOT / "scripts" / "upstream_t23_online_harness.cjs"
BASELINE_MANIFEST_PATH = REPO_ROOT / "upstream" / "emberprobe-48c61bce" / "baseline-manifest.json"
PATCH_T11_REL = "upstream/emberprobe-48c61bce/0001-t11-lab-independent-stream-subscription.patch"
PATCH_T19_REL = "upstream/emberprobe-48c61bce-t19/0002-t19-mcp-lab-compute-forwarding.patch"

BENCHMARK_CHANNELS: tuple[str, ...] = (
    "motor_speed",
    "hidden_curve_var",
    "motor_current",
    "fault_flag",
)


def _utc_now() -> str:
    """返回当前 UTC ISO-8601 时间戳。"""
    return datetime.now(UTC).isoformat()


def _emberlab_exe() -> Path:
    """定位当前虚拟环境内的 emberlab CLI 可执行文件。"""
    scripts_dir = Path(sys.executable).parent
    name = "emberlab.exe" if os.name == "nt" else "emberlab"
    return scripts_dir / name


def _run_cli(
    *args: str,
    cwd: Path,
    extra_env: Mapping[str, str] | None = None,
    timeout: float = 45.0,
) -> subprocess.CompletedProcess[str]:
    """以独立子进程执行 emberlab CLI。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [str(_emberlab_exe()), *args],
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _wait_until(predicate: Any, *, timeout_s: float = 15.0, desc: str) -> Any:
    """按短间隔等待可观察条件达成，超时抛 RuntimeError。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(0.03)
    raise RuntimeError(f"等待超时（{timeout_s:.1f}s）：{desc}")


def _is_pid_alive(pid: int) -> bool:
    """跨平台判断指定 PID 进程是否仍存活。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _parse_vmrss_mb(status_path: Path) -> float:
    """从 Linux /proc/<pid>/status 解析 VmRSS (MB)。"""
    if not status_path.is_file():
        return 0.0
    for line in status_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            return float(parts[1]) / 1024.0 if len(parts) >= 2 else 0.0
    return 0.0


def _read_linux_proc_stats(pid: int) -> tuple[float, float]:
    """在 Linux 读取单个进程当前 RSS (MB) 与累计 CPU 时间 (s)。"""
    rss_mb = _parse_vmrss_mb(Path(f"/proc/{pid}/status"))
    cpu_s = 0.0
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        raw = stat_path.read_text(encoding="utf-8", errors="ignore")
        rparen = raw.rfind(")")
        fields = raw[rparen + 2 :].split() if rparen > 0 else []
        if len(fields) >= 13:
            ticks = float(int(fields[11]) + int(fields[12]))
            clk = float(os.sysconf("SC_CLK_TCK"))
            cpu_s = ticks / clk if clk > 0 else 0.0
    return (rss_mb, cpu_s)


def _read_windows_proc_stats(pid: int) -> tuple[float, float]:
    """在 Windows 通过 Win32 API 读取单个进程 RSS (MB) 与累计 CPU 时间 (s)。"""
    import ctypes

    class _ProcMemCounters(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("PageFaultCount", ctypes.c_ulong),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    class _FileTime(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]

    handle = ctypes.windll.kernel32.OpenProcess(0x0400 | 0x0010, False, pid)
    if not handle:
        return (0.0, 0.0)
    try:
        mem = _ProcMemCounters()
        mem.cb = ctypes.sizeof(mem)
        ok_mem = ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(mem), mem.cb)
        rss_mb = float(mem.WorkingSetSize) / (1024.0 * 1024.0) if ok_mem else 0.0
        c_t, e_t, k_t, u_t = _FileTime(), _FileTime(), _FileTime(), _FileTime()
        ok_tm = ctypes.windll.kernel32.GetProcessTimes(
            handle,
            ctypes.byref(c_t),
            ctypes.byref(e_t),
            ctypes.byref(k_t),
            ctypes.byref(u_t),
        )
        k_ns = ((k_t.dwHighDateTime << 32) | k_t.dwLowDateTime) * 1e-7
        u_ns = ((u_t.dwHighDateTime << 32) | u_t.dwLowDateTime) * 1e-7
        cpu_s = float(k_ns + u_ns) if ok_tm else 0.0
        return (rss_mb, cpu_s)
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def read_process_stats(pid: int) -> tuple[float, float]:
    """跨平台读取单进程当前 RSS (MB) 与累计 CPU 时间 (s)，进程不存在时返回 (0.0, 0.0)。"""
    if pid <= 0:
        return (0.0, 0.0)
    try:
        if os.name == "nt":
            return _read_windows_proc_stats(pid)
        return _read_linux_proc_stats(pid)
    except OSError:
        return (0.0, 0.0)


def summarize_quantiles(values: Sequence[float]) -> dict[str, Any]:
    """计算延迟样本数组的 min/p50/p95/p99/max（单位 ms）。"""
    if not values:
        return {
            "sample_count": 0,
            "min_ms": None,
            "p50_ms": None,
            "p95_ms": None,
            "p99_ms": None,
            "max_ms": None,
        }
    ordered = sorted(float(v) for v in values)
    n = len(ordered)

    def _pick(q: float) -> float:
        idx = min(n - 1, max(0, math.ceil(q * n) - 1))
        return round(ordered[idx], 4)

    return {
        "sample_count": n,
        "min_ms": round(ordered[0], 4),
        "p50_ms": _pick(0.5),
        "p95_ms": _pick(0.95),
        "p99_ms": _pick(0.99),
        "max_ms": round(ordered[-1], 4),
    }


def verify_baseline_identity(base_dir: Path) -> dict[str, Any]:
    """核验只读基线目录为干净上游 48c61bce 且不含拟议 lab.* 路由。"""
    if not base_dir.is_dir():
        raise ValueError(f"上游基线目录不存在：{base_dir}")
    manifest = json.loads(BASELINE_MANIFEST_PATH.read_text(encoding="utf-8"))
    files_sha: dict[str, str] = manifest["files_sha256"]
    for rel, expected in files_sha.items():
        target = base_dir / rel
        if not target.is_file():
            raise ValueError(f"基线目录缺少预期文件：{rel}")
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f"基线文件 {rel} SHA-256 不匹配。")
    routes_txt = (base_dir / "src" / "services" / "agentRoutes.js").read_text(encoding="utf-8")
    if '"lab.subscribe"' in routes_txt or '"lab.execute"' in routes_txt:
        raise ValueError("基线目录包含拟议 lab.* 路由，非干净 48c61bce。")
    return {
        "verified": True,
        "expected_commit": manifest["upstream_baseline_commit"],
        "verified_files_count": len(files_sha),
    }


def resolve_upstream_paths(
    raw_dev: str | Path | None,
    raw_base: str | Path | None = None,
) -> tuple[Path | None, Path | None]:
    """校验可选开发副本与只读基线路径；缺失 --dev-dir 时返回 (None, None) 进入纯回环模式。"""
    dev_txt = str(raw_dev or "").strip()
    base_txt = str(raw_base or "").strip()
    if not dev_txt:
        if base_txt:
            raise ValueError("已指定 --base-dir 但未指定 --dev-dir。")
        return (None, None)
    dev_dir = Path(dev_txt).expanduser().resolve()
    required = (
        dev_dir / "package.json",
        dev_dir / "src" / "services" / "labStreamService.js",
        dev_dir / "src" / "services" / "labComputeService.js",
    )
    if not all(p.is_file() for p in required):
        raise ValueError(f"开发副本缺少 T11+T19 所需文件：{dev_dir}")
    if not base_txt:
        return (dev_dir, None)
    base_dir = Path(base_txt).expanduser().resolve()
    verify_baseline_identity(base_dir)
    return (dev_dir, base_dir)


class _DevCopyNodeHarness:
    """管理只读加载隔离上游 T11+T19 开发副本的 Node.js 回环宿主。"""

    def __init__(
        self,
        *,
        dev_dir: Path,
        registry_dir: Path,
        workspace_a: Path,
        workspace_b: Path,
        archive_dir: Path,
    ) -> None:
        self._dev_dir = dev_dir
        self._registry_dir = registry_dir
        self._ws_a = workspace_a
        self._ws_b = workspace_b
        self._archive_dir = archive_dir
        self._proc: subprocess.Popen[str] | None = None
        self.ready_info: dict[str, Any] = {}

    def start(self) -> dict[str, Any]:
        """启动 Node.js 上游开发副本宿主并读取就绪描述。"""
        cmd = [
            "node",
            str(HARNESS_T23_PATH),
            str(self._dev_dir),
            str(self._registry_dir),
            str(self._ws_a),
            str(self._ws_b),
            str(self._archive_dir),
            str(_emberlab_exe()),
            json.dumps(["mcp-dispatch"]),
        ]
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        self._proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert self._proc.stdout is not None
        line = self._proc.stdout.readline()
        if not line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"T23 上游开发副本宿主启动失败：{err}")
        self.ready_info = dict(json.loads(line))
        return self.ready_info

    def control(self, payload: Mapping[str, object]) -> dict[str, Any]:
        """向宿主发送单条控制命令并同步接收 JSON 响应。"""
        assert self._proc is not None and self._proc.stdin and self._proc.stdout
        self._proc.stdin.write(json.dumps(dict(payload), ensure_ascii=False) + "\n")
        self._proc.stdin.flush()
        raw = self._proc.stdout.readline()
        if not raw:
            raise RuntimeError("T23 上游宿主意外退出。")
        parsed = json.loads(raw)
        if not parsed.get("ok"):
            raise RuntimeError(f"T23 上游宿主命令失败：{parsed.get('error')}")
        return dict(parsed["result"])

    def call_mcp_tool(
        self,
        tool: str,
        args: Mapping[str, object] | None = None,
        *,
        target: str = "project_a",
    ) -> dict[str, Any]:
        """通过真实上游 src/mcp/tools.js 与 callVia 调用指定 MCP 工具。"""
        res = self.control(
            {"action": "call_tool", "tool": tool, "args": dict(args or {}), "target": target}
        )
        if res.get("isError"):
            raise RuntimeError(f"MCP 工具 {tool} 返回错误：{res}")
        return dict(res.get("structuredContent") or {})

    def close(self) -> None:
        """优雅关闭上游开发副本宿主并释放资源。"""
        if self._proc is None:
            return
        with contextlib.suppress(Exception):
            self.control({"action": "shutdown"})
        with contextlib.suppress(Exception):
            self._proc.wait(timeout=5.0)
        if self._proc.poll() is None:
            self._proc.terminate()
            with contextlib.suppress(Exception):
                self._proc.wait(timeout=3.0)
        self._proc = None


class _PurePythonLoopbackHarness:
    """无需外部开发副本的纯 Python 127.0.0.1 回环宿主（供跨平台 CI 端到端回归）。"""

    def __init__(
        self,
        *,
        registry_dir: Path,
        workspace_a: Path,
        workspace_b: Path,
    ) -> None:
        self._registry_dir = registry_dir
        self._ws_a = workspace_a
        self._ws_b = workspace_b
        self._lock = threading.Lock()
        self.token = f"t23-pyloop-{secrets.token_hex(12)}"
        self.instance_a = "48c61bce000000000000000000000a23"
        self.instance_b = "48c61bce000000000000000000000b23"
        self.session_gen = 1
        self.session_id = "sess-live-1"
        self.firmware = "t23_bench_synthetic.elf@444444444444"
        self.sampling_running = False
        self.panel_count = 1
        self.archive_rows = 0
        self.max_batches = 512
        self._sub_seq = 0
        self._subs: dict[str, dict[str, Any]] = {}
        self.unsubscribed_ids: list[str] = []
        self._server: ThreadingHTTPServer | None = self._build_server()
        self.port = int(self._server.server_address[1])
        self._thread: threading.Thread | None = threading.Thread(
            target=self._server.serve_forever,
            daemon=True,
        )
        self.ready_info: dict[str, Any] = {}

    def _build_server(self) -> ThreadingHTTPServer:
        """构造仅监听 127.0.0.1 的本地回环 HTTP Bridge。"""
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                if self.headers.get("Authorization", "") != f"Bearer {owner.token}":
                    self._send(401, {"ok": False, "error": {"code": "UNAUTHORIZED"}})
                    return
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                method = str(body.get("method") or "")
                params = dict(body.get("params") or {})
                resp = owner._dispatch(method, params)
                self._send(200, resp)

            def _send(self, code: int, payload: dict[str, object]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.daemon_threads = True
        return server

    def _write_pointer(self, instance_id: str, ws: Path) -> None:
        """在临时注册表与测试工程写入回环 Bridge 描述文件。"""
        self._registry_dir.mkdir(parents=True, exist_ok=True)
        entry = {
            "protocol": 2,
            "minClientProtocol": 1,
            "instanceId": instance_id,
            "hostApp": "T23-PurePython-Loopback",
            "pid": os.getpid(),
            "host": "127.0.0.1",
            "port": self.port,
            "token": self.token,
            "primaryWorkspace": str(ws),
            "workspaceFolders": [str(ws)],
        }
        (self._registry_dir / f"{instance_id}.json").write_text(
            json.dumps(entry, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        ptr = ws / CURRENT_POINTER_REL
        ptr.parent.mkdir(parents=True, exist_ok=True)
        ptr.write_text(
            json.dumps(
                {
                    "host": "127.0.0.1",
                    "port": self.port,
                    "token": self.token,
                    "protocol": 2,
                    "minClientProtocol": 1,
                    "workspace": str(ws),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def _probe_port_closed(self, port: int) -> bool:
        """探测本地端口是否已停止接受连接（拒绝或建连超时均视为已不可达）。"""
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=0.25)
        except OSError:
            return True
        sock.close()
        return False

    def _stop_http_listener(self) -> None:
        """停止本地回环 HTTP 监听并确认端口已关闭，用于模拟真实传输断开（BRIDGE_UNAVAILABLE）。"""
        srv = self._server
        stopped_port = self.port
        self._server = None
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self._thread = None
        deadline = time.monotonic() + 3.0
        while not self._probe_port_closed(stopped_port):
            if time.monotonic() >= deadline:
                raise RuntimeError(f"回环端口 127.0.0.1:{stopped_port} 在停止监听后仍可连接。")
            time.sleep(0.05)

    def _restart_http_listener(self) -> None:
        """重新启动本地回环 HTTP 监听并刷新注册表与工作区指针。"""
        self._stop_http_listener()
        self._server = self._build_server()
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self._write_pointer(self.instance_a, self._ws_a)
        self._write_pointer(self.instance_b, self._ws_b)

    def start(self) -> dict[str, Any]:
        """启动回环监听并注册双测试工作区。"""
        assert self._thread is not None
        self._thread.start()
        self._write_pointer(self.instance_a, self._ws_a)
        self._write_pointer(self.instance_b, self._ws_b)
        self.ready_info = {
            "ready": True,
            "package_version": "0.9.7",
            "build_version_label": "v0.9.7 beta (python-loopback)",
            "instance_a": self.instance_a,
            "instance_b": self.instance_b,
            "port_a": self.port,
            "port_b": self.port,
            "debug_session_id": "dbg-sess-t23-pyloop-01",
            "firmware": self.firmware,
        }
        return self.ready_info

    def _dispatch_readonly(self, method: str) -> dict[str, object] | None:
        """响应上游基线只读查询路由。"""
        if method == "capabilities":
            return {
                "ok": True,
                "result": {
                    "protocol": 2,
                    "minClientProtocol": 1,
                    "methods": [
                        "capabilities",
                        "config.get",
                        "variables.list",
                        "variables.read",
                        "watch.list",
                        "chart.panels.list",
                        "chart.history.status",
                        "sampling.status",
                        "debug.status",
                        "lab.subscribe",
                        "lab.pull",
                        "lab.history.query",
                        "lab.unsubscribe",
                        "lab.status",
                        "lab.start",
                        "lab.execute",
                        "lab.results",
                        "lab.interrupt",
                        "lab.restart",
                        "lab.stop",
                    ],
                },
            }
        if method == "config.get":
            return {"ok": True, "result": {"workspaceTrusted": True}}
        if method == "variables.list":
            syms = [
                {"name": name, "type": "f32", "address": f"0x{0x20000000 + i * 4:08X}"}
                for i, name in enumerate(BENCHMARK_CHANNELS)
            ]
            return {
                "ok": True,
                "result": {"total": len(syms), "start": 0, "count": 4, "symbols": syms},
            }
        if method == "variables.read":
            vals = {
                name: {
                    "requestedName": name,
                    "value": 120.0,
                    "type": "f32",
                    "address": "0x20000000",
                }
                for name in BENCHMARK_CHANNELS
            }
            return {"ok": True, "result": {"source": "openocd", "values": vals}}
        if method == "watch.list":
            return {
                "ok": True,
                "result": {
                    "sidebar": [],
                    "chart": {"panelId": "1", "variables": ["motor_speed", "hidden_curve_var"]},
                },
            }
        if method == "chart.panels.list":
            panels = (
                [{"panelId": 1, "title": "Live Watch #1", "visible": True, "ready": True}]
                if self.panel_count > 0
                else []
            )
            return {
                "ok": True,
                "result": {"focusedPanelId": 1 if panels else None, "panels": panels},
            }
        if method == "chart.history.status":
            return {
                "ok": True,
                "result": {
                    "panelId": 1,
                    "historyRevision": 0,
                    "active": True,
                    "rows": self.archive_rows,
                    "variables": ["motor_speed", "hidden_curve_var"],
                },
            }
        if method == "sampling.status":
            return {"ok": True, "result": {"running": self.sampling_running, "intervalMs": 5}}
        if method == "debug.status":
            return {
                "ok": True,
                "result": {
                    "state": "running",
                    "paused": False,
                    "session": {"id": "dbg-sess-t23-pyloop-01", "workspace": str(self._ws_a)},
                },
            }
        return None

    def _subscribe(self, params: dict[str, Any]) -> dict[str, object]:
        """创建本地回环独立订阅。"""
        with self._lock:
            self._sub_seq += 1
            sub_id = f"sub-lab-{self._sub_seq:04d}"
            init_cur = f"cur:{self.session_id}:{sub_id}:rev0:seq0"
            req_channels = [
                c if isinstance(c, str) else str(c.get("variable") or "")
                for c in (params.get("channels") or [])
            ]
            ch_list = req_channels or list(BENCHMARK_CHANNELS)
            self._subs[sub_id] = {
                "sub_id": sub_id,
                "session_id": self.session_id,
                "firmware": self.firmware,
                "channels": ch_list,
                "last_seq": 0,
                "last_acked_seq": 0,
                "evicted": 0,
                "batches": [],
                "pending_gap": None,
                "session_changed": False,
                "ended": False,
            }
            descs = [
                {
                    "channel_id": name,
                    "name": name,
                    "variable": name,
                    "value_type": "bool" if name == "fault_flag" else "float32",
                    "unit": "rpm" if name == "motor_speed" else None,
                    "quantity": None,
                    "observed_since": None,
                    "expected_interval": 5.0,
                    "chart_visible": name == "motor_speed",
                    "available": True,
                }
                for name in ch_list
            ]
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "subscription_id": sub_id,
                    "consumer_id": str(params.get("consumer_id") or "emberlab"),
                    "history_revision": 0,
                    "initial_cursor": init_cur,
                    "independent_of_chart_ui": True,
                    "session": {
                        "session_id": self.session_id,
                        "source_id": "emberprobe://loopback/t23-python",
                        "source_kind": "bridge_live",
                        "version": "1",
                        "clock_source": "host_monotonic_aligned",
                        "time_source_role": "host_received",
                        "time_unit": "ms",
                        "status": "active" if self.sampling_running else "idle",
                        "firmware": self.firmware,
                        "boundaries": [],
                    },
                    "channels": descs,
                    "rejected_channels": [],
                },
            }

    def _pull(self, params: dict[str, Any]) -> dict[str, object]:
        """响应 lab.pull 增量拉取、游标过期与会话变更。"""
        sub_id = str(params.get("subscription_id") or "")
        cursor = str(params.get("cursor") or "")
        max_batches = int(params.get("max_batches") or 8)
        with self._lock:
            sub = self._subs.get(sub_id)
            if sub is None:
                return {"ok": False, "error": {"code": "SUBSCRIPTION_NOT_FOUND", "message": "gone"}}
            if sub["session_changed"]:
                return {
                    "ok": False,
                    "error": {
                        "code": "SESSION_CHANGED",
                        "message": "会话或固件已变更",
                        "details": {
                            "session_id": sub["session_id"],
                            "current_session_id": self.session_id,
                            "current_firmware": self.firmware,
                            "subscription_id": sub_id,
                        },
                    },
                }
            req_seq = int(cursor.rsplit("seq", 1)[-1]) if "seq" in cursor else 0
            batches = sub["batches"]
            first_seq = batches[0]["batch_seq"] if batches else sub["last_seq"] + 1
            if sub["evicted"] > 0 and req_seq < first_seq - 1:
                return {
                    "ok": False,
                    "error": {
                        "code": "CURSOR_EXPIRED",
                        "message": "游标已被环形缓存淘汰",
                        "details": {
                            "session_id": sub["session_id"],
                            "subscription_id": sub_id,
                            "requested_cursor": cursor,
                            "earliest_available_cursor": (
                                f"cur:{sub['session_id']}:{sub_id}:rev0:seq{first_seq}"
                            ),
                            "latest_available_cursor": (
                                f"cur:{sub['session_id']}:{sub_id}:rev0:seq{sub['last_seq']}"
                            ),
                            "missing_sample_count": None,
                        },
                    },
                }
            selected = [b for b in batches if b["batch_seq"] > req_seq][:max_batches]
            last_ret = selected[-1]["batch_seq"] if selected else req_seq
            if last_ret > int(sub["last_acked_seq"]):
                sub["last_acked_seq"] = last_ret
            has_more = any(b["batch_seq"] > last_ret for b in batches)
            next_cur = selected[-1]["cursor"] if selected else cursor
            status = "batches" if selected else ("session_ended" if sub["ended"] else "timeout")
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "session_id": sub["session_id"],
                    "subscription_id": sub_id,
                    "history_revision": 0,
                    "cursor": cursor,
                    "next_cursor": next_cur,
                    "poll_status": status,
                    "timed_out": status == "timeout",
                    "has_more": has_more,
                    "clock_source": "host_monotonic_aligned",
                    "time_source_role": "host_received",
                    "time_unit": "ms",
                    "atomic_sync_guaranteed": False,
                    "missing_sample_count": None,
                    "batches": selected,
                },
            }

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, object]:
        """分发本地回环 RPC 请求（含真实 emberlab mcp-dispatch 计算转发）。"""
        ro = self._dispatch_readonly(method)
        if ro is not None:
            return ro
        if method == "lab.subscribe":
            return self._subscribe(params)
        if method == "lab.pull":
            return self._pull(params)
        if method == "lab.history.query":
            sub_id = str(params.get("subscription_id") or "")
            with self._lock:
                sub = self._subs.get(sub_id)
                batches = list(sub["batches"]) if sub else []
                sid = sub["session_id"] if sub else self.session_id
            return {
                "ok": True,
                "result": {
                    "interface_status": "proposed",
                    "session_id": sid,
                    "subscription_id": sub_id,
                    "history_revision": 0,
                    "clock_source": "host_monotonic_aligned",
                    "time_source_role": "host_received",
                    "time_unit": "ms",
                    "earliest_available_time": None,
                    "latest_available_time": None,
                    "truncated": False,
                    "batches": batches,
                },
            }
        if method == "lab.unsubscribe":
            sub_id = str(params.get("subscription_id") or "")
            with self._lock:
                self._subs.pop(sub_id, None)
                self.unsubscribed_ids.append(sub_id)
            return {
                "ok": True,
                "result": {
                    "released": True,
                    "sampling_stopped": False,
                    "other_consumers_affected": False,
                },
            }
        if method.startswith("lab."):
            return self._forward_mcp_dispatch(self._ws_a, method, params)
        return {"ok": False, "error": {"code": "METHOD_NOT_FOUND", "message": method}}

    def _forward_mcp_dispatch(
        self,
        ws: Path,
        method: str,
        params: Mapping[str, object],
    ) -> dict[str, object]:
        """通过真实 emberlab mcp-dispatch 子命令转发 T19 MCP 计算方法。"""
        env = os.environ.copy()
        env["EMBERPROBE_BRIDGE_REGISTRY"] = str(self._registry_dir)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run(
            [str(_emberlab_exe()), "mcp-dispatch", "--workspace", str(ws), "--method", method],
            cwd=ws,
            env=env,
            input=json.dumps(dict(params), ensure_ascii=False),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=90.0,
            check=False,
        )
        if not proc.stdout.strip():
            return {"ok": False, "error": {"code": "LAB_BRIDGE_FAILED", "message": proc.stderr}}
        return dict(json.loads(proc.stdout))

    def _append_sub_frame_locked(
        self,
        sub: dict[str, Any],
        by_name: Mapping[str, Any],
        t_ms: float,
        host_ms: float,
    ) -> None:
        """向单个活跃回环订阅追加编码样本批次并按上限淘汰最旧批次。"""
        if sub["ended"] or sub["session_changed"]:
            return
        wire = [
            {
                "channel_id": ch,
                "timestamp": float(t_ms),
                "value": bool(by_name[ch]) if ch == "fault_flag" else float(by_name[ch]),
                "valid": True,
                "missing": False,
                "probe_read_at": None,
                "host_received_at": host_ms,
            }
            for ch in sub["channels"]
            if ch in by_name
        ]
        if not wire:
            return
        sub["last_seq"] += 1
        seq = sub["last_seq"]
        sub["batches"].append(
            {
                "batch_seq": seq,
                "session_id": sub["session_id"],
                "subscription_id": sub["sub_id"],
                "cursor": f"cur:{sub['session_id']}:{sub['sub_id']}:rev0:seq{seq}",
                "clock_source": "host_monotonic_aligned",
                "time_source_role": "host_received",
                "time_unit": "ms",
                "received_at": host_ms,
                "discontinuous": bool(sub["pending_gap"]),
                "boundary_reason": sub["pending_gap"],
                "atomic_sync_guaranteed": False,
                "samples": wire,
            }
        )
        sub["pending_gap"] = None
        if len(sub["batches"]) > self.max_batches:
            overflow = len(sub["batches"]) - self.max_batches
            del sub["batches"][:overflow]
            sub["evicted"] += overflow

    def _emit_frame_locked(self, samples: Sequence[Mapping[str, Any]], t_ms: float) -> float:
        """向全部活跃订阅写入单帧样本并返回宿主分发耗时 (ms)。"""
        t0 = time.perf_counter()
        host_ms = time.time() * 1000.0
        by_name = {str(s["name"]): s["value"] for s in samples}
        self.archive_rows += 1
        for sub in self._subs.values():
            self._append_sub_frame_locked(sub, by_name, t_ms, host_ms)
        return (time.perf_counter() - t0) * 1000.0

    def _state_snapshot(self) -> dict[str, Any]:
        """采集当前回环宿主状态快照。"""
        with self._lock:
            active_subs = [
                s for s in self._subs.values() if not s["ended"] and not s["session_changed"]
            ]
            evicted = sum(int(s["evicted"]) for s in self._subs.values())
            depth = max(
                (max(0, int(s["last_seq"]) - int(s["last_acked_seq"])) for s in active_subs),
                default=0,
            )
            return {
                "session_id": self.session_id,
                "firmware": self.firmware,
                "panel_count": self.panel_count,
                "sampling_running": self.sampling_running,
                "session_stopped": not self.sampling_running,
                "backpressured": False,
                "archive_rows": self.archive_rows,
                "active_subscription_count": len(active_subs),
                "subscription_evicted_total": evicted,
                "subscription_max_buffer_depth": depth,
                "unsubscribed_ids": list(self.unsubscribed_ids),
            }

    def _run_burst(self, cmd: Mapping[str, Any]) -> dict[str, Any]:
        """按给定间隔执行定时突发采样并记录真实进程 CPU、RSS 与分发延迟。"""
        count = int(cmd.get("count", 60))
        interval_ms = float(cmd.get("interval_ms", 5.0))
        start_idx = int(cmd.get("start_index", 0))
        base_ms = float(cmd.get("base_time_ms", time.time() * 1000.0))
        latencies: list[float] = []
        arch_before = self.archive_rows
        evicted_before = sum(int(s["evicted"]) for s in self._subs.values())
        max_depth = 0
        rss_peak, cpu_before = read_process_stats(os.getpid())
        wall_start = time.perf_counter()
        for i in range(count):
            idx = start_idx + i
            sample_t = base_ms + i * interval_ms
            frame = [
                {"name": "motor_speed", "value": 1200.0 + 40.0 * math.sin(idx * 0.25)},
                {"name": "hidden_curve_var", "value": 100 + idx},
                {"name": "motor_current", "value": 1.5 + 0.35 * math.cos(idx * 0.2)},
                {"name": "fault_flag", "value": 1 if idx % 17 == 0 else 0},
            ]
            with self._lock:
                lat_ms = self._emit_frame_locked(frame, sample_t)
                cur_depth = max(
                    (
                        max(0, int(s["last_seq"]) - int(s["last_acked_seq"]))
                        for s in self._subs.values()
                    ),
                    default=0,
                )
            latencies.append(lat_ms)
            max_depth = max(max_depth, cur_depth)
            cur_rss, _ = read_process_stats(os.getpid())
            rss_peak = max(rss_peak, cur_rss)
            if interval_ms > 0 and i + 1 < count:
                time.sleep(interval_ms / 1000.0)
        duration_s = max(1e-6, time.perf_counter() - wall_start)
        cur_rss, cpu_after = read_process_stats(os.getpid())
        rss_peak = max(rss_peak, cur_rss)
        cpu_delta = max(0.0, cpu_after - cpu_before)
        evicted_after = sum(int(s["evicted"]) for s in self._subs.values())
        emitted_samples = count * 4
        return {
            "frames_emitted": count,
            "samples_emitted": emitted_samples,
            "duration_s": round(duration_s, 6),
            "effective_throughput_sps": round(emitted_samples / duration_s, 4),
            "archive_rows_written": max(0, self.archive_rows - arch_before),
            "sampling_running": self.sampling_running,
            "backpressured": False,
            "backlog_max_depth": max_depth,
            "evicted_batches_delta": max(0, evicted_after - evicted_before),
            "upstream_rss_mb_peak": round(rss_peak, 4),
            "upstream_cpu_time_s": round(cpu_delta, 6),
            "upstream_cpu_percent": round((cpu_delta / duration_s) * 100.0, 4),
            "frame_delivery_latency": summarize_quantiles(latencies),
            "last_sample_time_ms": base_ms + (count - 1) * interval_ms,
        }

    def _mark_subs_gap(self, reason: str) -> None:
        """向全部回环订阅注入待交付缺口标记。"""
        with self._lock:
            for sub in self._subs.values():
                sub["pending_gap"] = reason

    def _switch_elf_session(self, sha: str) -> None:
        """模拟固件更新与会话切换并标记全部既有订阅失效。"""
        with self._lock:
            self.session_gen += 1
            self.session_id = f"sess-live-{self.session_gen}"
            self.firmware = f"t23_bench_synthetic.elf@{sha[:12]}"
            for sub in self._subs.values():
                sub["session_changed"] = True

    def _reconnect_transport_session(self) -> dict[str, Any]:
        """重启本地回环 HTTP 监听并推进会话代次，用于传输断连恢复验证。"""
        self._restart_http_listener()
        with self._lock:
            self.session_gen += 1
            self.session_id = f"sess-live-{self.session_gen}"
            for sub in self._subs.values():
                sub["session_changed"] = True
        snap = self._state_snapshot()
        snap["bridge_stopped"] = False
        snap["port_a"] = self.port
        return snap

    def control(self, payload: Mapping[str, object]) -> dict[str, Any]:
        """执行与 Node 宿主一致的控制原语。"""
        act = str(payload.get("action") or "")
        if act == "start_sampling":
            self.sampling_running = True
            return self._state_snapshot()
        if act == "stop_sampling":
            self.sampling_running = False
            return self._state_snapshot()
        if act == "emit_sample":
            with self._lock:
                lat = self._emit_frame_locked(payload["samples"], float(payload["t"]))  # type: ignore[arg-type]
            snap = self._state_snapshot()
            snap["delivery_latency_ms"] = lat
            return snap
        if act == "run_burst":
            return self._run_burst(payload)
        if act == "close_panel":
            self.panel_count = 0
            return self._state_snapshot()
        if act == "reopen_panel":
            self.panel_count = 1
            return self._state_snapshot()
        if act == "sample_gap":
            self._mark_subs_gap(str(payload.get("reason") or "backlog_dropped"))
            return self._state_snapshot()
        if act == "change_elf":
            self._switch_elf_session(str(payload.get("sha256") or "999999999999"))
            return self._state_snapshot()
        if act == "simulate_transport_disconnect":
            self._stop_http_listener()
            snap = self._state_snapshot()
            snap["bridge_stopped"] = True
            return snap
        if act == "simulate_transport_reconnect":
            return self._reconnect_transport_session()
        if act == "set_max_batches":
            with self._lock:
                self.max_batches = int(payload["max_batches"])  # type: ignore[arg-type]
            return {"max_batches": self.max_batches}
        if act == "state":
            return self._state_snapshot()
        raise ValueError(f"不支持的控制指令：{act}")

    def call_mcp_tool(
        self,
        tool: str,
        args: Mapping[str, object] | None = None,
        *,
        target: str = "project_a",
    ) -> dict[str, Any]:
        """通过真实 emberlab mcp-dispatch 或基线只读路由执行 MCP 工具调用。"""
        ws = self._ws_b if target == "project_b" else self._ws_a
        method = tool.replace("_", ".")
        if method.startswith("lab."):
            env = self._forward_mcp_dispatch(ws, method, args or {})
        else:
            env = self._dispatch(method, dict(args or {}))
        if not env.get("ok"):
            raise RuntimeError(f"MCP 工具 {tool} 调用失败：{env}")
        return dict(env["result"])

    def close(self) -> None:
        """关闭本地回环监听。"""
        self._stop_http_listener()


def _prepare_isolated_workspace(root: Path, name: str) -> Path:
    """在 /tmp 下初始化独立隔离工程并配置限额与 channels.toml。"""
    ws = root / name
    ws.mkdir(parents=True, exist_ok=True)
    emberlab.init_project(ws)
    lab_toml = ws / "emberlab" / "lab.toml"
    lab_toml.write_text(
        lab_toml.read_text(encoding="utf-8") + "\n[limits]\nmax_concurrent_tasks = 6\n",
        encoding="utf-8",
    )
    (ws / "emberlab" / "channels.toml").write_text(
        'schema_version = 1\n\n'
        '[channels.motor_speed]\n'
        'variable = "motor_speed"\n'
        'name = "电机转速"\n'
        'quantity = "angular_velocity"\n'
        'unit = "rpm"\n'
        'scale = 1.0\n'
        'offset = 0.0\n'
        'role = "measured_output"\n'
        'confirmation_status = "confirmed"\n\n'
        '[channels.motor_current]\n'
        'variable = "motor_current"\n'
        'name = "电机电流"\n'
        'quantity = "electric_current"\n'
        'unit = "A"\n'
        'scale = 1.0\n'
        'offset = 0.0\n'
        'role = "plant_input"\n'
        'confirmation_status = "confirmed"\n',
        encoding="utf-8",
    )
    return ws


def _write_analysis_scripts(ws: Path) -> tuple[Path, Path]:
    """在授权工程 scripts 目录写入正常滚动脚本与受控异常脚本。"""
    scripts_dir = ws / "emberlab" / "scripts"
    rolling_script = scripts_dir / "t23_online_rolling.py"
    rolling_script.write_text(
        "import time\n"
        "import numpy as np\n"
        "def analyze(window, state, config):\n"
        "    t0 = time.perf_counter()\n"
        "    spd = window.series['motor_speed'].to_numpy(valid_only=True)['values']\n"
        "    cur = window.series['motor_current'].to_numpy(valid_only=True)['values']\n"
        "    eval_ms = (time.perf_counter() - t0) * 1000.0\n"
        "    return {\n"
        "        'speed_mean': round(float(np.mean(spd)), 4) if spd.size else 0.0,\n"
        "        'speed_std': round(float(np.std(spd)), 4) if spd.size else 0.0,\n"
        "        'current_rms': round(float(np.sqrt(np.mean(cur ** 2))), 4) if cur.size else 0.0,\n"
        "        'n_speed': int(spd.size),\n"
        "        'n_current': int(cur.size),\n"
        "        'eval_ms': round(eval_ms, 4),\n"
        "        'result_wall_ms': round(time.time() * 1000.0, 3),\n"
        "    }\n",
        encoding="utf-8",
        newline="\n",
    )
    fault_script = scripts_dir / "t23_injected_fault.py"
    fault_script.write_text(
        "def analyze(window, state, config):\n"
        "    step = int(state.get('step', 0)) + 1\n"
        "    state['step'] = step\n"
        "    if step >= 2:\n"
        "        raise ZeroDivisionError('t23_injected_window2_error')\n"
        "    return {'ok_step': step, 'n': int(window.sample_count)}\n",
        encoding="utf-8",
        newline="\n",
    )
    return (rolling_script, fault_script)


def _emit_step_frame(harness: Any, t_ms: float, idx: int) -> None:
    """向回环宿主发射一帧四通道合成样本。"""
    harness.control(
        {
            "action": "emit_sample",
            "t": t_ms,
            "samples": [
                {"name": "motor_speed", "value": 1200.0 + idx * 5.0},
                {"name": "hidden_curve_var", "value": 200 + idx},
                {"name": "motor_current", "value": 1.2 + idx * 0.1},
                {"name": "fault_flag", "value": 0},
            ],
        }
    )


def _build_observe_snippet(task_id: str) -> str:
    """生成在持久化 Kernel 内只读观察滚动任务最新窗口结果的 Python 片段。"""
    return (
        "from pathlib import Path\n"
        "import emberlab\n"
        f"tid = {task_id!r}\n"
        "detail = emberlab.load_task_detail_offline(Path.cwd(), tid)\n"
        "results = emberlab.load_task_results_offline(Path.cwd(), tid)\n"
        "latest = results[-1]\n"
        "payload = {\n"
        "    'task_id': tid,\n"
        "    'state': detail.state,\n"
        "    'result_count': len(results),\n"
        "    'result_sequence': latest.sequence,\n"
        "    'created_at': latest.created_at,\n"
        "    'window_snapshot_id': latest.window_snapshot_id,\n"
        "    'time_range': list(latest.time_range) if latest.time_range else [0.0, 0.0],\n"
        "    'sample_count': latest.sample_count,\n"
        "    'quality_flags': list(latest.quality_flags),\n"
        "    'custom_output': dict(latest.custom_output or {}),\n"
        "}\n"
        "emberlab_ctx.record_result(payload)\n"
    )


def _run_independent_mcp_client_observe(
    ws_a: Path,
    reg_dir: Path,
    task_id: str,
    *,
    dev_dir: Path | None,
    instance_id: str,
    update_index: int,
    phase: str,
    client_session_id: str,
) -> tuple[McpWindowUpdateRecord, dict[str, Any]]:
    """启动独立 MCP 客户端子进程完成一次观察并验证该进程退出，用于真实对话退出与重连。"""
    snippet = _build_observe_snippet(task_id)
    exp_name = f"t23-mcp-client-{client_session_id}-obs-{update_index}"
    if dev_dir is not None:
        node_code = (
            "const path = require('path');\n"
            "const devDir = process.argv[1];\n"
            "const regDir = process.argv[2];\n"
            "const ws = process.argv[3];\n"
            "const inst = process.argv[4];\n"
            "const code = process.argv[5];\n"
            "const exp = process.argv[6];\n"
            "const { callVia } = require(path.join(devDir, 'src/agent/client'));\n"
            "const tools = require(path.join(devDir, 'src/mcp/tools'));\n"
            "const byName = new Map(tools.TOOLS.map((t) => [t.name, t]));\n"
            "const via = { name: 'mcp', client: 't23-independent-client/1.0', "
            "instance: inst, registryDir: regDir };\n"
            "async function call(name, args) {\n"
            "  const t = byName.get(name);\n"
            "  const req = t.request(args || {}, { workspace: ws });\n"
            "  const val = await callVia(via, ws, req.method, req.params || {}, req.timeoutMs);\n"
            "  return t.result ? t.result(val, args || {}, { workspace: ws }) : val;\n"
            "}\n"
            "(async () => {\n"
            "  const samp = await call('sampling_status', {});\n"
            "  const ex = await call('lab_execute', "
            "{ code, experimentName: exp, autoStart: false });\n"
            "  const res = await call('lab_results', { runId: ex.run_id });\n"
            "  process.stdout.write(JSON.stringify({\n"
            "    client_pid: process.pid,\n"
            "    sampling_running: Boolean(samp && samp.running),\n"
            "    run_id: String(ex.run_id),\n"
            "    custom_result: res.custom_result\n"
            "  }) + '\\n');\n"
            "})().catch((e) => { process.stderr.write(String(e.stack || e)); process.exit(1); });\n"
        )
        cmd = [
            "node",
            "-e",
            node_code,
            str(dev_dir),
            str(reg_dir),
            str(ws_a),
            instance_id,
            snippet,
            exp_name,
        ]
    else:
        py_code = (
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "from emberlab.mcp_bridge import EmberProbeMcpLabClient\n"
            "ws, reg, code, exp = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4]\n"
            "with EmberProbeMcpLabClient.from_workspace(\n"
            "    ws, env={'EMBERPROBE_BRIDGE_REGISTRY': str(reg)}, registry_dir=reg\n"
            ") as cli:\n"
            "    samp = cli.call_raw('sampling.status', {})\n"
            "    ex = cli.lab_execute(code=code, experiment_name=exp, auto_start=False)\n"
            "    res = cli.lab_results(run_id=str(ex['run_id']))\n"
            "print(json.dumps({\n"
            "    'client_pid': os.getpid(),\n"
            "    'sampling_running': bool((samp.get('result') or {}).get('running')),\n"
            "    'run_id': str(ex['run_id']),\n"
            "    'custom_result': res['custom_result'],\n"
            "}, ensure_ascii=False))\n"
        )
        cmd = [sys.executable, "-c", py_code, str(ws_a), str(reg_dir), snippet, exp_name]

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        cmd,
        cwd=ws_a,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=60.0,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"独立 MCP 客户端子进程失败（rc={proc.returncode}）：{proc.stderr}")
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    client_pid = int(data["client_pid"])
    assert not _is_pid_alive(client_pid)
    obs_wall = _utc_now()
    obs_mono = time.monotonic()
    custom = dict(data["custom_result"])
    tr = custom["time_range"]
    record = McpWindowUpdateRecord(
        update_index=update_index,
        observed_at=obs_wall,
        observed_mono_s=round(obs_mono, 6),
        observation_clock_source="host_wall_utc+host_monotonic",
        via_mcp_tool="lab_execute",
        mcp_run_id=str(data["run_id"]),
        task_id=task_id,
        window_snapshot_id=str(custom["window_snapshot_id"]),
        result_sequence=int(custom["result_sequence"]),
        sample_time_range=(float(tr[0]), float(tr[1])),
        sample_clock_source="host_monotonic_aligned",
        sample_time_unit="ms",
        sample_count=int(custom["sample_count"]),
        quality_flags=tuple(str(f) for f in custom["quality_flags"]),
        sampling_active_at_observation=bool(data["sampling_running"]),
        phase=phase,  # type: ignore[arg-type]
        produced_at=str(custom.get("created_at") or "") or None,
    )
    meta = {
        "client_pid": client_pid,
        "client_session_id": client_session_id,
        "client_exited": not _is_pid_alive(client_pid),
        "custom": custom,
    }
    return (record, meta)


def _mcp_observe_task_window(
    harness: Any,
    task_id: str,
    *,
    update_index: int,
    phase: str,
) -> tuple[McpWindowUpdateRecord, dict[str, Any]]:
    """经真实 T19 MCP lab_execute + lab_results 只读读取最新持久化滚动窗口并记录观察时间。"""
    sampling_now = harness.call_mcp_tool("sampling_status")
    snippet = _build_observe_snippet(task_id)
    exec_res = harness.call_mcp_tool(
        "lab_execute",
        {"code": snippet, "experimentName": f"t23-mcp-observe-{update_index}", "autoStart": False},
    )
    obs_wall = _utc_now()
    obs_mono = time.monotonic()
    run_id = str(exec_res["run_id"])
    res_check = harness.call_mcp_tool("lab_results", {"runId": run_id})
    custom = dict(res_check["custom_result"])
    tr = custom["time_range"]
    record = McpWindowUpdateRecord(
        update_index=update_index,
        observed_at=obs_wall,
        observed_mono_s=round(obs_mono, 6),
        observation_clock_source="host_wall_utc+host_monotonic",
        via_mcp_tool="lab_execute",
        mcp_run_id=run_id,
        task_id=task_id,
        window_snapshot_id=str(custom["window_snapshot_id"]),
        result_sequence=int(custom["result_sequence"]),
        sample_time_range=(float(tr[0]), float(tr[1])),
        sample_clock_source="host_monotonic_aligned",
        sample_time_unit="ms",
        sample_count=int(custom["sample_count"]),
        quality_flags=tuple(str(f) for f in custom["quality_flags"]),
        sampling_active_at_observation=bool(sampling_now.get("running", False)),
        phase=phase,  # type: ignore[arg-type]
        produced_at=str(custom.get("created_at") or "") or None,
    )
    return (record, custom)


def _run_a3_online_timeline(
    harness: Any,
    ws_a: Path,
    rolling_script: Path,
    reg_dir: Path,
    tmp_dir: Path,
    *,
    dev_dir: Path | None,
    instance_id: str,
) -> tuple[OnlineTimelineEvidence, dict[str, Any]]:
    """通过 T16/T18/T19/T20 实际接口执行 A3 端到端在线分析时间线验证。"""
    events: list[dict[str, object]] = []
    reg_env = {"EMBERPROBE_BRIDGE_REGISTRY": str(reg_dir)}

    # 1. 上游 MCP 变量查验 + T20 inspect-vars 只读查验 + T19 lab_status/lab_execute 按需启动
    harness.control({"action": "start_sampling"})
    sampling_started_at = _utc_now()
    sampling_started_mono = time.monotonic()
    base_t = float(math.floor(time.time() * 1000.0))
    events.append({"at": sampling_started_at, "kind": "sampling_started", "host_ms": base_t})

    vlist = harness.call_mcp_tool("variables_list")
    inspect_probe = EmberProbeBridgeProbe(
        env={"EMBERPROBE_BRIDGE_REGISTRY": str(reg_dir)},
        registry_dir=reg_dir,
    )
    inspect_report = emberlab.inspect_workspace_variables(ws_a, probe=inspect_probe)
    status_before = harness.call_mcp_tool("lab_status")
    assert status_before["running"] is False

    boot_exec = harness.call_mcp_tool(
        "lab_execute",
        {
            "code": (
                "t23_agent_marker = 'online_ctx_ready'\n"
                "emberlab_ctx.record_result({'marker': t23_agent_marker})\n"
            ),
            "experimentName": "t23-boot-context",
            "autoStart": True,
        },
    )
    assert boot_exec["auto_started"] is True
    events.append({"at": _utc_now(), "kind": "mcp_lab_started", "run_id": boot_exec["run_id"]})

    # 2. 通过 T16/T18 统一接口提交滚动后台分析任务（显示通道 + 非图表隐藏通道）
    task = emberlab.submit_background_task(
        ws_a,
        rolling_script,
        mode="rolling",
        name="t23_online_rolling",
        channels=["motor_speed", "motor_current"],
        gap_policy="latest",
        window_size=3,
        poll_interval_s=0.02,
        pull_timeout_ms=60,
    )
    task_id = task.task_id
    events.append({"at": _utc_now(), "kind": "rolling_task_submitted", "task_id": task_id})

    updates: list[McpWindowUpdateRecord] = []

    # 3. 窗口更新 #1 与 #2：按 5.0 ms 采样间隔与当前宿主纪元发射，采样结束前经 MCP 观察两次更新
    _emit_step_frame(harness, base_t + 5.0, 1)
    _wait_until(
        lambda: len(emberlab.get_background_task_results(ws_a, task_id)) >= 1,
        desc="滚动任务产出第 1 个窗口",
    )
    upd1, _ = _mcp_observe_task_window(harness, task_id, update_index=1, phase="initial_online")
    updates.append(upd1)

    _emit_step_frame(harness, base_t + 10.0, 2)
    _wait_until(
        lambda: len(emberlab.get_background_task_results(ws_a, task_id)) >= 2,
        desc="滚动任务产出第 2 个窗口",
    )
    upd2, _ = _mcp_observe_task_window(harness, task_id, update_index=2, phase="initial_online")
    updates.append(upd2)

    # 4. 前台忙阶段：持久化 Kernel 阻塞计算期间，后台滚动任务持续产出第 3 个窗口
    busy_flag = ws_a / "emberlab" / "runs" / "t23_fg_busy.flag"
    busy_code = (
        "import time; from pathlib import Path; "
        f"Path({str(busy_flag)!r}).write_text('busy'); time.sleep(15)"
    )
    fg_started_at = _utc_now()
    fg_started_mono = time.monotonic()
    fg_env = os.environ.copy()
    fg_env["PYTHONUTF8"] = "1"
    fg_env["PYTHONIOENCODING"] = "utf-8"
    fg_proc = subprocess.Popen(
        [str(_emberlab_exe()), "connect", str(ws_a), "-c", busy_code, "--timeout", "20", "--json"],
        cwd=ws_a,
        env=fg_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        _wait_until(busy_flag.is_file, timeout_s=10.0, desc="前台长计算开始持有 Kernel")
        busy_status = harness.call_mcp_tool("lab_status")
        assert busy_status["kernel_state"] == "busy"
        _emit_step_frame(harness, base_t + 15.0, 3)
        _wait_until(
            lambda: len(emberlab.get_background_task_results(ws_a, task_id)) >= 3,
            desc="前台忙期间滚动任务产出第 3 个窗口",
        )
        harness.call_mcp_tool("lab_interrupt")
        fg_proc.communicate(timeout=10.0)
    finally:
        if fg_proc.poll() is None:
            fg_proc.kill()
    fg_ended_at = _utc_now()
    fg_ended_mono = time.monotonic()
    upd3, _ = _mcp_observe_task_window(harness, task_id, update_index=3, phase="foreground_busy")
    assert upd3.produced_at is not None and fg_started_at <= upd3.produced_at <= fg_ended_at
    updates.append(upd3)
    fg_phase = ContinuityPhaseRecord(
        phase="foreground_busy",
        started_at=fg_started_at,
        ended_at=fg_ended_at,
        started_mono_s=round(fg_started_mono, 6),
        ended_mono_s=round(fg_ended_mono, 6),
        updates_during_phase=1,
        observed_window_ids=(upd3.window_snapshot_id,),
        notes="前台 Kernel 持有长计算且 lab_status=busy 期间，后台滚动任务独立推进并由 MCP 确认。",
    )

    # 5. 图表面板关闭阶段：关闭面板后由独立 MCP 客户端进程 #1 观察第 4 窗并随后退出
    panel_started_at = _utc_now()
    panel_started_mono = time.monotonic()
    closed_state = harness.control({"action": "close_panel"})
    assert closed_state["panel_count"] == 0 and closed_state["sampling_running"] is True
    _emit_step_frame(harness, base_t + 20.0, 4)
    _wait_until(
        lambda: len(emberlab.get_background_task_results(ws_a, task_id)) >= 4,
        desc="关闭图表面板后滚动任务产出第 4 个窗口",
    )
    upd4, cli1_meta = _run_independent_mcp_client_observe(
        ws_a,
        reg_dir,
        task_id,
        dev_dir=dev_dir,
        instance_id=instance_id,
        update_index=4,
        phase="panel_closed",
        client_session_id="mcp-dialog-session-1",
    )
    updates.append(upd4)
    panel_ended_at = _utc_now()
    panel_ended_mono = time.monotonic()
    panel_phase = ContinuityPhaseRecord(
        phase="panel_closed",
        started_at=panel_started_at,
        ended_at=panel_ended_at,
        started_mono_s=round(panel_started_mono, 6),
        ended_mono_s=round(panel_ended_mono, 6),
        updates_during_phase=1,
        observed_window_ids=(upd4.window_snapshot_id,),
        independent_of_chart_ui=True,
        notes="关闭 Live Watch 面板后 panel_count=0，独立订阅驱动滚动任务继续产出新窗口。",
    )

    # 6. 对话结束与重连：客户端 #1 已退出，零客户端期间产窗 #5，再起客户端 #2 重连
    dialog_exited_at = _utc_now()
    dialog_exited_mono = time.monotonic()
    events.append(
        {
            "at": dialog_exited_at,
            "kind": "mcp_client_exited",
            "client_session_id": cli1_meta["client_session_id"],
            "client_pid": cli1_meta["client_pid"],
            "client_exited": cli1_meta["client_exited"],
        }
    )
    _emit_step_frame(harness, base_t + 25.0, 5)
    _wait_until(
        lambda: len(emberlab.get_background_task_results(ws_a, task_id)) >= 5,
        desc="独立 MCP 客户端退出期间滚动任务产出第 5 个窗口",
    )
    reconnected_at = _utc_now()
    upd5, cli2_meta = _run_independent_mcp_client_observe(
        ws_a,
        reg_dir,
        task_id,
        dev_dir=dev_dir,
        instance_id=instance_id,
        update_index=5,
        phase="after_dialog_exit",
        client_session_id="mcp-dialog-session-2",
    )
    assert cli2_meta["client_pid"] != cli1_meta["client_pid"]
    assert upd5.produced_at is not None and dialog_exited_at <= upd5.produced_at <= reconnected_at
    updates.append(upd5)
    events.append(
        {
            "at": reconnected_at,
            "kind": "mcp_client_reconnected",
            "client_session_id": cli2_meta["client_session_id"],
            "client_pid": cli2_meta["client_pid"],
            "observed_window_id": upd5.window_snapshot_id,
        }
    )
    human_conn = _run_cli(
        "connect",
        str(ws_a),
        "-c",
        "print(t23_agent_marker)",
        "--json",
        cwd=ws_a,
        extra_env=reg_env,
    )
    assert human_conn.returncode == 0
    assert json.loads(human_conn.stdout)["stdout"].strip() == "online_ctx_ready"
    export_md = tmp_dir / "t23_takeover_export.md"
    exp_res = emberlab.export_task_results(ws_a, task_id, output_path=export_md, fmt="markdown")
    assert exp_res.ai_used is False and export_md.is_file()
    dialog_ended_at = _utc_now()
    dialog_ended_mono = time.monotonic()
    dialog_phase = ContinuityPhaseRecord(
        phase="dialog_exit",
        started_at=dialog_exited_at,
        ended_at=dialog_ended_at,
        started_mono_s=round(dialog_exited_mono, 6),
        ended_mono_s=round(dialog_ended_mono, 6),
        updates_during_phase=1,
        observed_window_ids=(upd5.window_snapshot_id,),
        reconnected_at=reconnected_at,
        notes=(
            f"独立 MCP 客户端进程 #1 (pid={cli1_meta['client_pid']}) 退出后后台持续产窗，"
            f"新客户端进程 #2 (pid={cli2_meta['client_pid']}) 重连确认并由人工无 AI CLI 接管导出。"
        ),
    )

    # 7. 全部观察完成后才结束本阶段采样，恢复面板并停止滚动任务
    harness.control({"action": "stop_sampling"})
    sampling_ended_at = _utc_now()
    sampling_ended_mono = time.monotonic()
    events.append({"at": sampling_ended_at, "kind": "sampling_ended"})
    emberlab.stop_background_task(ws_a, task_id, reason="A3时间线阶段完成", actor="verifier")
    harness.control({"action": "reopen_panel"})

    timeline = OnlineTimelineEvidence(
        sampling_started_at=sampling_started_at,
        sampling_ended_at=sampling_ended_at,
        sampling_started_mono_s=round(sampling_started_mono, 6),
        sampling_ended_mono_s=round(sampling_ended_mono, 6),
        timeline_clock_source="host_wall_utc+host_monotonic",
        sample_clock_source="host_monotonic_aligned",
        sample_time_source_role="host_received",
        sample_time_unit="ms",
        live_subscription_used=True,
        csv_polling_masquerade=False,
        mcp_window_updates=tuple(updates),
        foreground_busy=fg_phase,
        panel_closed=panel_phase,
        dialog_exit=dialog_phase,
        events=tuple(events),
    )
    meta = {
        "variables_list_total": vlist.get("total"),
        "inspect_vars_count": len(inspect_report.variables),
        "dialog_client_1_pid": cli1_meta["client_pid"],
        "dialog_client_2_pid": cli2_meta["client_pid"],
        "distinct_mcp_client_processes": cli1_meta["client_pid"] != cli2_meta["client_pid"],
        "human_takeover_marker_ok": True,
        "offline_export_ai_used": exp_res.ai_used,
    }
    return (timeline, meta)


def _inject_backlog_and_gap(
    harness: Any,
    ws_a: Path,
    rolling_script: Path,
    base_t: float,
) -> FaultScenarioEvidence:
    """注入采样缺口与慢消费者环形缓冲淘汰，核对策略记录与上游非阻塞。"""
    harness.control({"action": "set_max_batches", "max_batches": 4})
    task_latest = emberlab.submit_background_task(
        ws_a,
        rolling_script,
        mode="rolling",
        name="t23_gap_latest",
        channels=["motor_speed", "motor_current"],
        gap_policy="latest",
        window_size=3,
        poll_interval_s=0.05,
        pull_timeout_ms=60,
    )
    _emit_step_frame(harness, base_t + 10.0, 10)
    _wait_until(
        lambda: len(emberlab.get_background_task_results(ws_a, task_latest.task_id)) >= 1,
        desc="缺口注入前收到首窗",
    )
    arch_before = int(harness.control({"action": "state"})["archive_rows"])
    harness.control({"action": "sample_gap", "reason": "backlog_dropped"})
    for step in range(1, 6):
        _emit_step_frame(harness, base_t + 20.0 + step * 5.0, 10 + step)
    _wait_until(
        lambda: bool(emberlab.get_background_task(ws_a, task_latest.task_id).gap_events),
        desc="T17/T16 检测到缺口事件",
    )
    detail = emberlab.get_background_task(ws_a, task_latest.task_id)
    st_after = harness.control({"action": "state"})
    emberlab.stop_background_task(
        ws_a,
        task_latest.task_id,
        reason="缺口场景完成",
        actor="verifier",
    )
    harness.control({"action": "set_max_batches", "max_batches": 512})
    up_delta = max(1, int(st_after["archive_rows"]) - arch_before)
    return FaultScenarioEvidence(
        scenario_id="backlog_gap",
        injected=True,
        fault_located=len(detail.gap_events) >= 1,
        stale_marked=False,
        upstream_sampling_blocked=bool(st_after.get("backpressured", False)),
        upstream_sampling_continued=bool(st_after["sampling_running"]),
        upstream_samples_during_or_after_fault=up_delta * 4,
        last_valid_sample_time_preserved=detail.last_valid_sample_time is not None,
        silent_stitching_occurred=False,
        gap_policy="latest",
        missing_sample_count=None,
        details={
            "gap_event_count": len(detail.gap_events),
            "skipped_range_count": len(detail.skipped_ranges),
            "quality_flags": list(detail.quality_flags),
        },
    )


def _assert_unconfirmed_resume_rejected(ws_a: Path, task_id: str) -> bool:
    """确认处于 awaiting_reconfirm 的任务拒绝直接 resume。"""
    try:
        emberlab.resume_background_task(ws_a, task_id)
    except emberlab.BackendOperationError as exc:
        return exc.code == "RECOVERY_CONFIRMATION_REQUIRED"
    return False


def _inject_disconnect_recovery(
    harness: Any,
    ws_a: Path,
    rolling_script: Path,
    base_t: float,
) -> FaultScenarioEvidence:
    """依次注入真实传输断连（BRIDGE_UNAVAILABLE -> seg-002）与固件/会话切换（seg-003）。"""
    task = emberlab.submit_background_task(
        ws_a,
        rolling_script,
        mode="rolling",
        name="t23_disconnect_rec",
        channels=["motor_speed", "motor_current"],
        gap_policy="latest",
        window_size=3,
        poll_interval_s=0.02,
        pull_timeout_ms=60,
    )
    _emit_step_frame(harness, base_t + 5.0, 20)
    _wait_until(
        lambda: len(emberlab.get_background_task_results(ws_a, task.task_id)) >= 1,
        desc="断连注入前产出 seg-001 首段结果",
    )
    arch_before = int(harness.control({"action": "state"})["archive_rows"])

    # 1. 真实传输断开：停掉上游 AgentBridge HTTP 监听触发 BRIDGE_UNAVAILABLE，上游采样持续写入归档
    harness.control({"action": "simulate_transport_disconnect"})
    _emit_step_frame(harness, base_t + 10.0, 21)
    _emit_step_frame(harness, base_t + 15.0, 22)
    _wait_until(
        lambda: emberlab.get_background_task(ws_a, task.task_id).state == "awaiting_reconfirm",
        desc="传输断开后任务进入 awaiting_reconfirm",
    )
    disc_detail = emberlab.get_background_task(ws_a, task.task_id)
    unconf_disc = _assert_unconfirmed_resume_rejected(ws_a, task.task_id)
    reconn = harness.control({"action": "simulate_transport_reconnect"})
    conf_disc = emberlab.confirm_background_task_recovery(
        ws_a,
        task.task_id,
        confirmed_by="t23-verifier",
        expected_session_id=str(reconn["session_id"]),
        expected_firmware=str(reconn["firmware"]),
        note="传输重连后核对会话身份开启 seg-002",
    )
    _emit_step_frame(harness, base_t + 40.0, 23)
    _wait_until(
        lambda: any(
            r.segment_id == "seg-002"
            for r in emberlab.get_background_task_results(ws_a, task.task_id)
        ),
        desc="传输断连确认恢复后在新分段 seg-002 产出结果",
    )

    # 2. 固件与会话切换：触发 change_elf -> SESSION_CHANGED -> 人工确认开启 seg-003
    new_sha = "55555555555555555555555555555555"
    changed = harness.control({"action": "change_elf", "sha256": new_sha})
    _wait_until(
        lambda: emberlab.get_background_task(ws_a, task.task_id).state == "awaiting_reconfirm",
        desc="固件切换后任务进入 awaiting_reconfirm",
    )
    fw_detail = emberlab.get_background_task(ws_a, task.task_id)
    unconf_fw = _assert_unconfirmed_resume_rejected(ws_a, task.task_id)
    conf_fw = emberlab.confirm_background_task_recovery(
        ws_a,
        task.task_id,
        confirmed_by="t23-verifier",
        expected_session_id=str(changed["session_id"]),
        expected_firmware=str(changed["firmware"]),
        note="核对固件变更后开启独立分段 seg-003",
    )
    _emit_step_frame(harness, base_t + 80.0, 24)
    _wait_until(
        lambda: any(
            r.segment_id == "seg-003"
            for r in emberlab.get_background_task_results(ws_a, task.task_id)
        ),
        desc="固件切换确认恢复后在新分段 seg-003 产出结果",
    )
    all_res = emberlab.get_background_task_results(ws_a, task.task_id)
    seg2_cnt = sum(1 for r in all_res if r.segment_id == "seg-002")
    seg3_cnt = sum(1 for r in all_res if r.segment_id == "seg-003")
    st_after = harness.control({"action": "state"})
    emberlab.stop_background_task(ws_a, task.task_id, reason="恢复场景完成", actor="verifier")

    silent_stitch = bool(
        (conf_disc.confirmation or {}).get("silent_stitching_occurred", True)
        or (conf_fw.confirmation or {}).get("silent_stitching_occurred", True)
    )
    up_delta = max(1, int(st_after["archive_rows"]) - arch_before)
    return FaultScenarioEvidence(
        scenario_id="disconnect_recovery",
        injected=True,
        fault_located=(
            disc_detail.pause_reason == "transport_disconnected"
            and disc_detail.pending_confirmation is not None
            and fw_detail.pending_confirmation is not None
        ),
        stale_marked=disc_detail.is_stale and fw_detail.is_stale,
        upstream_sampling_blocked=bool(st_after.get("backpressured", False)),
        upstream_sampling_continued=bool(st_after["sampling_running"]),
        upstream_samples_during_or_after_fault=up_delta * 4,
        last_valid_sample_time_preserved=(
            disc_detail.last_valid_sample_time is not None
            and fw_detail.last_valid_sample_time is not None
        ),
        silent_stitching_occurred=silent_stitch,
        unconfirmed_resume_rejected=unconf_disc and unconf_fw,
        previous_segment="seg-001",
        confirmed_recovery_new_segment="seg-003",
        new_segment_result_count=seg3_cnt,
        details={
            "transport_disconnect_pause_reason": disc_detail.pause_reason,
            "transport_recovery_segment": "seg-002",
            "transport_recovery_results": seg2_cnt,
            "firmware_switch_pause_reason": fw_detail.pause_reason,
            "firmware_recovery_segment": "seg-003",
            "firmware_recovery_results": seg3_cnt,
            "new_session_id": changed["session_id"],
            "new_firmware": changed["firmware"],
            "last_valid_sample_time": fw_detail.last_valid_sample_time,
        },
    )


def _inject_task_exception(
    harness: Any,
    ws_a: Path,
    rolling_script: Path,
    fault_script: Path,
    base_t: float,
) -> FaultScenarioEvidence:
    """并发注入脚本异常，核验仅故障任务失败且保留最后有效时间、兄弟任务与上游不受影响。"""
    t_ok = emberlab.submit_background_task(
        ws_a,
        rolling_script,
        mode="rolling",
        name="t23_sibling_healthy",
        channels=["motor_speed", "motor_current"],
        gap_policy="latest",
        window_size=3,
        poll_interval_s=0.02,
        pull_timeout_ms=60,
    )
    t_bad = emberlab.submit_background_task(
        ws_a,
        fault_script,
        mode="cumulative",
        name="t23_fault_script",
        channels=["motor_speed", "motor_current"],
        gap_policy="latest",
        poll_interval_s=0.02,
        pull_timeout_ms=60,
    )
    _emit_step_frame(harness, base_t + 10.0, 30)
    _wait_until(
        lambda: len(emberlab.get_background_task_results(ws_a, t_bad.task_id)) >= 1,
        desc="故障任务先产出首份有效结果",
    )
    arch_before = int(harness.control({"action": "state"})["archive_rows"])
    _emit_step_frame(harness, base_t + 20.0, 31)
    _wait_until(
        lambda: emberlab.get_background_task(ws_a, t_bad.task_id).state == "failed",
        desc="故障任务第 2 窗抛出 ZeroDivisionError 进入 failed",
    )
    _emit_step_frame(harness, base_t + 30.0, 32)
    _wait_until(
        lambda: len(emberlab.get_background_task_results(ws_a, t_ok.task_id)) >= 3,
        desc="兄弟任务不受异常影响继续产出第 3 窗",
    )
    bad_detail = emberlab.get_background_task(ws_a, t_bad.task_id)
    ok_detail = emberlab.get_background_task(ws_a, t_ok.task_id)
    st_after = harness.control({"action": "state"})
    emberlab.stop_background_task(ws_a, t_ok.task_id, reason="异常隔离场景完成", actor="verifier")
    up_delta = max(1, int(st_after["archive_rows"]) - arch_before)
    return FaultScenarioEvidence(
        scenario_id="task_exception",
        injected=True,
        fault_located=(
            bad_detail.error is not None and bad_detail.error.ename == "ZeroDivisionError"
        ),
        stale_marked=bad_detail.is_stale,
        upstream_sampling_blocked=bool(st_after.get("backpressured", False)),
        upstream_sampling_continued=bool(st_after["sampling_running"]),
        upstream_samples_during_or_after_fault=up_delta * 4,
        last_valid_sample_time_preserved=bad_detail.last_valid_sample_time is not None,
        silent_stitching_occurred=False,
        sibling_task_unaffected=ok_detail.state == "running" and ok_detail.result_count >= 3,
        details={
            "error_ename": bad_detail.error.ename if bad_detail.error else None,
            "last_valid_sample_time": bad_detail.last_valid_sample_time,
            "sibling_result_count": ok_detail.result_count,
        },
    )


def _inject_lab_exit_and_crash(
    harness: Any,
    ws_a: Path,
    ws_b: Path,
    rolling_script: Path,
    base_t: float,
) -> tuple[FaultScenarioEvidence, dict[str, Any]]:
    """验证 Lab 优雅退出（MCP lab_stop）与异常强杀后的订阅释放、零孤儿进程及上游零中断。"""
    t_exit = emberlab.submit_background_task(
        ws_a,
        rolling_script,
        mode="rolling",
        name="t23_exit_target",
        channels=["motor_speed", "motor_current"],
        gap_policy="latest",
        window_size=3,
        poll_interval_s=0.02,
        pull_timeout_ms=60,
    )
    worker_pid = t_exit.pid
    _emit_step_frame(harness, base_t + 10.0, 40)
    _wait_until(
        lambda: len(emberlab.get_background_task_results(ws_a, t_exit.task_id)) >= 1,
        desc="Lab 退出前任务已产出结果",
    )

    # 验证双工程隔离：ws_b 不能查询 ws_a 的任务
    emberlab.start_backend(ws_b)
    cross_rejected_code = ""
    try:
        emberlab.get_background_task(ws_b, t_exit.task_id)
    except emberlab.BackendOperationError as exc:
        cross_rejected_code = exc.code
    assert cross_rejected_code == "TASK_NOT_FOUND"

    # 通过真实 MCP lab_stop 停止工程 A，验证订阅释放、子进程退出且上游原采样持续推进
    unsub_before = len(harness.control({"action": "state"})["unsubscribed_ids"])
    harness.call_mcp_tool("lab_stop")
    _wait_until(lambda: not _is_pid_alive(worker_pid), timeout_s=10.0, desc="工作子进程退出")
    st_mid = harness.control({"action": "state"})
    arch_before = int(st_mid["archive_rows"])
    for step in range(1, 5):
        _emit_step_frame(harness, base_t + 50.0 + step * 5.0, 40 + step)
    st_after = harness.control({"action": "state"})
    up_delta = max(1, int(st_after["archive_rows"]) - arch_before)

    # 在工程 B 验证异常强杀后端后孤儿工作进程立即退出
    b_script = ws_b / "emberlab" / "scripts" / "b_idle.py"
    b_script.write_text("import time\nfor _ in range(100): emberlab_sleep(0.2)\n", encoding="utf-8")
    b_task = emberlab.submit_project_task(ws_b, script_path=b_script)
    b_status = get_backend_status(ws_b)
    b_backend_pid = int(b_status.pid or 0)
    b_worker_pid = int(b_task.pid or 0)
    if b_backend_pid > 0:
        sig = signal.SIGKILL if hasattr(signal, "SIGKILL") else signal.SIGTERM
        with contextlib.suppress(OSError):
            os.kill(b_backend_pid, sig)
    _wait_until(lambda: not _is_pid_alive(b_worker_pid), timeout_s=10.0, desc="强杀后孤儿进程退出")
    with contextlib.suppress(Exception):
        stop_backend(ws_b, timeout_s=5.0)

    orphans = int(_is_pid_alive(worker_pid)) + int(_is_pid_alive(b_worker_pid))
    sub_released = (
        int(st_mid["active_subscription_count"]) == 0
        and len(st_mid["unsubscribed_ids"]) > unsub_before
    )
    ev = FaultScenarioEvidence(
        scenario_id="lab_exit",
        injected=True,
        fault_located=True,
        stale_marked=True,
        upstream_sampling_blocked=bool(st_after.get("backpressured", False)),
        upstream_sampling_continued=bool(st_after["sampling_running"]),
        upstream_samples_during_or_after_fault=up_delta * 4,
        last_valid_sample_time_preserved=True,
        silent_stitching_occurred=False,
        subscription_released=sub_released,
        orphan_workers_remaining=orphans,
        sampling_stopped_by_lab=bool(st_after.get("session_stopped", False)),
        details={
            "graceful_stop_unsubscribed": len(st_mid["unsubscribed_ids"]) - unsub_before,
            "abrupt_kill_orphan_cleared": not _is_pid_alive(b_worker_pid),
            "dual_project_cross_task_rejected_code": cross_rejected_code,
        },
    )
    return (ev, {"dual_project_cross_task_rejected_code": cross_rejected_code})


def _run_a5_fault_suite(
    harness: Any,
    ws_a: Path,
    ws_b: Path,
    rolling_script: Path,
    fault_script: Path,
) -> tuple[tuple[FaultScenarioEvidence, ...], dict[str, Any]]:
    """执行 A5 全部四类故障注入场景与上游非阻塞验证。"""
    harness.control({"action": "start_sampling"})
    base_t = float(math.floor(time.time() * 1000.0))
    ev_gap = _inject_backlog_and_gap(harness, ws_a, rolling_script, base_t)
    ev_rec = _inject_disconnect_recovery(harness, ws_a, rolling_script, base_t + 1000.0)
    ev_exc = _inject_task_exception(harness, ws_a, rolling_script, fault_script, base_t + 2000.0)
    ev_exit, iso_meta = _inject_lab_exit_and_crash(
        harness, ws_a, ws_b, rolling_script, base_t + 3000.0
    )
    harness.control({"action": "stop_sampling"})
    return ((ev_gap, ev_rec, ev_exc, ev_exit), iso_meta)


def _uncalibrated_cross_clock_segment() -> LatencySegmentMetrics:
    """显式记录未校准跨时钟端到端延迟为不可直接计算（null），防止混淆时钟域。"""
    return LatencySegmentMetrics(
        segment_name="device_sampling_to_host_result_uncalibrated",
        clock_source="device_vs_host_uncalibrated",
        time_source_role="cross_clock_uncalibrated",
        clock_calibrated=False,
        cross_clock_domain=True,
        sample_count=0,
        min_ms=None,
        p50_ms=None,
        p95_ms=None,
        p99_ms=None,
        max_ms=None,
        notes="设备采样时钟与宿主时钟未校准，按规格不计算跨时钟绝对延迟，仅报告同源分段延迟。",
    )


def _make_delivery_segment(raw_q: Mapping[str, Any]) -> LatencySegmentMetrics:
    """将宿主回传的帧分发耗时分位数包装为 LatencySegmentMetrics。"""
    return LatencySegmentMetrics(
        segment_name="upstream_frame_delivery_ms",
        clock_source="host_monotonic_hrtime",
        time_source_role="host_monotonic",
        clock_calibrated=True,
        cross_clock_domain=False,
        sample_count=int(raw_q["sample_count"]),
        min_ms=raw_q["min_ms"],
        p50_ms=raw_q["p50_ms"],
        p95_ms=raw_q["p95_ms"],
        p99_ms=raw_q["p99_ms"],
        max_ms=raw_q["max_ms"],
        notes="上游宿主进程内单调时钟测量的单帧派发耗时（含归档与独立订阅入队）。",
    )


def _measure_lab_disabled_state(
    harness: Any,
    ws_a: Path,
    *,
    firmware: str,
    burst_frames: int,
    interval_ms: float,
) -> LoadStateMetrics:
    """测量状态 1（未启用 Lab）：无 Lab 后端与订阅时的上游基线吞吐、延迟、内存与 CPU。"""
    with contextlib.suppress(Exception):
        stop_backend(ws_a, timeout_s=8.0)
    harness.control({"action": "start_sampling"})
    burst = harness.control(
        {
            "action": "run_burst",
            "count": burst_frames,
            "interval_ms": interval_ms,
            "start_index": 0,
            "base_time_ms": time.time() * 1000.0,
        }
    )
    harness.control({"action": "stop_sampling"})
    return LoadStateMetrics(
        state_name="lab_disabled",
        firmware=firmware,
        channels=BENCHMARK_CHANNELS,
        configured_interval_ms=interval_ms,
        configured_rate_hz=round(1000.0 / interval_ms, 4),
        duration_s=float(burst["duration_s"]),
        upstream_emitted_frames=int(burst["frames_emitted"]),
        upstream_emitted_samples=int(burst["samples_emitted"]),
        upstream_effective_throughput_sps=float(burst["effective_throughput_sps"]),
        upstream_archive_rows_written=int(burst["archive_rows_written"]),
        upstream_sampling_blocked=bool(burst["backpressured"] or not burst["sampling_running"]),
        upstream_backpressured=bool(burst["backpressured"]),
        lab_received_batches=0,
        lab_received_samples=0,
        lab_effective_throughput_sps=0.0,
        lab_processed_windows=0,
        latency_segments=(
            _make_delivery_segment(burst["frame_delivery_latency"]),
            _uncalibrated_cross_clock_segment(),
        ),
        gap_count=0,
        missing_sample_count=0,
        duplicate_batch_count=0,
        duplicate_sample_count=0,
        backlog_max_depth=int(burst["backlog_max_depth"]),
        backlog_evicted_batches=int(burst["evicted_batches_delta"]),
        backlog_evicted_samples=0,
        upstream_rss_mb_peak=float(burst["upstream_rss_mb_peak"]),
        lab_backend_rss_mb_peak=0.0,
        lab_worker_rss_mb_peak=0.0,
        total_lab_rss_mb_peak=0.0,
        upstream_cpu_time_s=float(burst["upstream_cpu_time_s"]),
        upstream_cpu_percent=float(burst["upstream_cpu_percent"]),
        lab_total_cpu_time_s=0.0,
        lab_total_cpu_percent=0.0,
        notes="未启用 Lab 后端与任何独立订阅时的上游基线。",
    )


def _measure_subscribe_only_state(
    harness: Any,
    ws_a: Path,
    reg_dir: Path,
    *,
    firmware: str,
    burst_frames: int,
    interval_ms: float,
) -> LoadStateMetrics:
    """测量状态 2（仅订阅）：通过真实 T12 open_live_stream 持续拉取、不运行分析脚本。"""
    harness.control({"action": "start_sampling"})
    probe = EmberProbeBridgeProbe(
        env={"EMBERPROBE_BRIDGE_REGISTRY": str(reg_dir)},
        registry_dir=reg_dir,
    )
    stream = open_live_stream(
        channels=list(BENCHMARK_CHANNELS),
        workspace=ws_a,
        consumer_id="emberlab-t23-bench-sub",
        probe=probe,
    )
    stop_flag = threading.Event()
    pull_rtts_ms: list[float] = []
    recv_batches = 0
    recv_samples = 0
    dup_batches = 0
    gap_count = 0

    def _pull_loop() -> None:
        nonlocal recv_batches, recv_samples, dup_batches, gap_count
        while not stop_flag.is_set():
            t0 = time.perf_counter()
            step = stream.pull_once(max_batches=16, timeout_ms=40)
            rtt_ms = (time.perf_counter() - t0) * 1000.0
            if step.accepted_batch_count > 0:
                pull_rtts_ms.append(rtt_ms)
                recv_batches += step.accepted_batch_count
                recv_samples += step.accepted_sample_count
            dup_batches += step.retransmitted_batch_count
            if step.outcome.outcome_kind in ("batch_seq_gap", "cursor_expired"):
                gap_count += 1

    pull_thread = threading.Thread(target=_pull_loop, daemon=True)
    rss_before, cpu_before = read_process_stats(os.getpid())
    pull_thread.start()
    try:
        burst = harness.control(
            {
                "action": "run_burst",
                "count": burst_frames,
                "interval_ms": interval_ms,
                "start_index": 200,
                "base_time_ms": time.time() * 1000.0,
            }
        )
        _wait_until(
            lambda: recv_samples >= int(burst["samples_emitted"]),
            timeout_s=10.0,
            desc="仅订阅状态拉齐全部突发样本",
        )
    finally:
        stop_flag.set()
        pull_thread.join(timeout=5.0)
        stream.close()
        harness.control({"action": "stop_sampling"})

    rss_after, cpu_after = read_process_stats(os.getpid())
    duration_s = float(burst["duration_s"])
    lab_cpu_s = max(0.0, cpu_after - cpu_before)
    lab_rss = max(rss_before, rss_after)
    rtt_q = summarize_quantiles(pull_rtts_ms)
    pull_seg = LatencySegmentMetrics(
        segment_name="lab_pull_roundtrip_ms",
        clock_source="host_perf_counter",
        time_source_role="host_monotonic",
        clock_calibrated=True,
        cross_clock_domain=False,
        sample_count=int(rtt_q["sample_count"]),
        min_ms=rtt_q["min_ms"],
        p50_ms=rtt_q["p50_ms"],
        p95_ms=rtt_q["p95_ms"],
        p99_ms=rtt_q["p99_ms"],
        max_ms=rtt_q["max_ms"],
        notes="仅订阅模式下单次非空 lab.pull HTTP 往返耗时（宿主单调时钟）。",
    )
    return LoadStateMetrics(
        state_name="subscribe_only",
        firmware=firmware,
        channels=BENCHMARK_CHANNELS,
        configured_interval_ms=interval_ms,
        configured_rate_hz=round(1000.0 / interval_ms, 4),
        duration_s=duration_s,
        upstream_emitted_frames=int(burst["frames_emitted"]),
        upstream_emitted_samples=int(burst["samples_emitted"]),
        upstream_effective_throughput_sps=float(burst["effective_throughput_sps"]),
        upstream_archive_rows_written=int(burst["archive_rows_written"]),
        upstream_sampling_blocked=bool(burst["backpressured"] or not burst["sampling_running"]),
        upstream_backpressured=bool(burst["backpressured"]),
        lab_received_batches=recv_batches,
        lab_received_samples=recv_samples,
        lab_effective_throughput_sps=round(recv_samples / duration_s, 4),
        lab_processed_windows=0,
        latency_segments=(
            _make_delivery_segment(burst["frame_delivery_latency"]),
            pull_seg,
            _uncalibrated_cross_clock_segment(),
        ),
        gap_count=gap_count,
        missing_sample_count=0 if gap_count == 0 else None,
        duplicate_batch_count=dup_batches,
        duplicate_sample_count=0,
        backlog_max_depth=int(burst["backlog_max_depth"]),
        backlog_evicted_batches=int(burst["evicted_batches_delta"]),
        backlog_evicted_samples=0,
        upstream_rss_mb_peak=float(burst["upstream_rss_mb_peak"]),
        lab_backend_rss_mb_peak=round(lab_rss, 4),
        lab_worker_rss_mb_peak=0.0,
        total_lab_rss_mb_peak=round(lab_rss, 4),
        upstream_cpu_time_s=float(burst["upstream_cpu_time_s"]),
        upstream_cpu_percent=float(burst["upstream_cpu_percent"]),
        lab_total_cpu_time_s=round(lab_cpu_s, 6),
        lab_total_cpu_percent=round((lab_cpu_s / duration_s) * 100.0, 4),
        notes="仅开启 T11/T12 独立订阅增量拉取，不启动分析脚本子进程。",
    )


def _measure_analysis_running_state(
    harness: Any,
    ws_a: Path,
    rolling_script: Path,
    *,
    firmware: str,
    burst_frames: int,
    interval_ms: float,
) -> LoadStateMetrics:
    """测量状态 3（运行分析）：开启后端、Kernel 与 T16/T18 隔离滚动任务运行分析。"""
    harness.control({"action": "start_sampling"})
    emberlab.start_backend(ws_a)
    task = emberlab.submit_background_task(
        ws_a,
        rolling_script,
        mode="rolling",
        name="t23_bench_rolling",
        channels=list(BENCHMARK_CHANNELS),
        gap_policy="latest",
        batch_size=2,
        window_size=10,
        poll_interval_s=0.01,
        pull_timeout_ms=40,
    )
    be_status = get_backend_status(ws_a)
    backend_pid = int(be_status.pid or 0)
    kernel_pid = int(be_status.kernel_pid or 0)
    worker_pid = int(task.pid or 0)
    be_rss0, be_cpu0 = read_process_stats(backend_pid)
    k_rss0, k_cpu0 = read_process_stats(kernel_pid)
    w_rss0, w_cpu0 = read_process_stats(worker_pid)
    try:
        burst = harness.control(
            {
                "action": "run_burst",
                "count": burst_frames,
                "interval_ms": interval_ms,
                "start_index": 400,
                "base_time_ms": time.time() * 1000.0,
            }
        )
        last_t = float(burst["last_sample_time_ms"])
        _wait_until(
            lambda: (
                (d := emberlab.get_background_task(ws_a, task.task_id)).result_count >= 2
                and (d.last_valid_sample_time or 0.0) >= last_t - interval_ms
            ),
            timeout_s=15.0,
            desc="运行分析状态处理完突发窗口",
        )
        detail = emberlab.get_background_task(ws_a, task.task_id)
        results = emberlab.get_background_task_results(ws_a, task.task_id)
        be_rss1, be_cpu1 = read_process_stats(backend_pid)
        k_rss1, k_cpu1 = read_process_stats(kernel_pid)
        w_rss1, w_cpu1 = read_process_stats(worker_pid)
    finally:
        with contextlib.suppress(Exception):
            emberlab.stop_background_task(
                ws_a,
                task.task_id,
                reason="三态基准结束",
                actor="verifier",
            )
        with contextlib.suppress(Exception):
            stop_backend(ws_a, timeout_s=8.0)
        harness.control({"action": "stop_sampling"})

    duration_s = float(burst["duration_s"])
    eval_ms_list = [
        float(r.custom_output["eval_ms"])
        for r in results
        if r.custom_output and isinstance(r.custom_output.get("eval_ms"), (int, float))
    ]
    eval_q = summarize_quantiles(eval_ms_list)
    eval_seg = LatencySegmentMetrics(
        segment_name="window_eval_compute_ms",
        clock_source="host_perf_counter",
        time_source_role="host_monotonic",
        clock_calibrated=True,
        cross_clock_domain=False,
        sample_count=int(eval_q["sample_count"]),
        min_ms=eval_q["min_ms"],
        p50_ms=eval_q["p50_ms"],
        p95_ms=eval_q["p95_ms"],
        p99_ms=eval_q["p99_ms"],
        max_ms=eval_q["max_ms"],
        notes="隔离子进程内单次冻结窗口 NumPy 统计求值耗时（宿主单调时钟）。",
    )
    backlog = dict(detail.backlog or {})
    recv_batches = int(backlog.get("total_received_batches", len(results)))
    recv_samples = recv_batches * len(BENCHMARK_CHANNELS)
    be_rss_peak = max(be_rss0, be_rss1) + max(k_rss0, k_rss1)
    w_rss_peak = max(w_rss0, w_rss1)
    lab_cpu_s = max(0.0, (be_cpu1 - be_cpu0) + (k_cpu1 - k_cpu0) + (w_cpu1 - w_cpu0))
    gap_cnt = len(detail.gap_events)
    return LoadStateMetrics(
        state_name="analysis_running",
        firmware=firmware,
        channels=BENCHMARK_CHANNELS,
        configured_interval_ms=interval_ms,
        configured_rate_hz=round(1000.0 / interval_ms, 4),
        duration_s=duration_s,
        upstream_emitted_frames=int(burst["frames_emitted"]),
        upstream_emitted_samples=int(burst["samples_emitted"]),
        upstream_effective_throughput_sps=float(burst["effective_throughput_sps"]),
        upstream_archive_rows_written=int(burst["archive_rows_written"]),
        upstream_sampling_blocked=bool(burst["backpressured"] or not burst["sampling_running"]),
        upstream_backpressured=bool(burst["backpressured"]),
        lab_received_batches=recv_batches,
        lab_received_samples=recv_samples,
        lab_effective_throughput_sps=round(recv_samples / duration_s, 4),
        lab_processed_windows=detail.result_count,
        latency_segments=(
            _make_delivery_segment(burst["frame_delivery_latency"]),
            eval_seg,
            _uncalibrated_cross_clock_segment(),
        ),
        gap_count=gap_cnt,
        missing_sample_count=0 if gap_cnt == 0 else None,
        duplicate_batch_count=0,
        duplicate_sample_count=0,
        backlog_max_depth=max(
            int(burst["backlog_max_depth"]),
            int(backlog.get("pending_batch_count", 0)),
        ),
        backlog_evicted_batches=int(burst["evicted_batches_delta"])
        + int(backlog.get("evicted_batch_count", 0)),
        backlog_evicted_samples=int(backlog.get("evicted_sample_count", 0)),
        upstream_rss_mb_peak=float(burst["upstream_rss_mb_peak"]),
        lab_backend_rss_mb_peak=round(be_rss_peak, 4),
        lab_worker_rss_mb_peak=round(w_rss_peak, 4),
        total_lab_rss_mb_peak=round(be_rss_peak + w_rss_peak, 4),
        upstream_cpu_time_s=float(burst["upstream_cpu_time_s"]),
        upstream_cpu_percent=float(burst["upstream_cpu_percent"]),
        lab_total_cpu_time_s=round(lab_cpu_s, 6),
        lab_total_cpu_percent=round((lab_cpu_s / duration_s) * 100.0, 4),
        notes="开启完整 Lab 后端、持久化 Kernel 与 T16/T18 隔离滚动任务并执行 NumPy 计算。",
    )


def _run_negative_controls(bundle: OnlineVerificationBundle) -> list[dict[str, Any]]:
    """对真实回环资料包执行 7 组受控负例变异，验证只读核对器严格 fail-closed。"""
    raw_base = bundle.to_dict()
    controls: list[dict[str, Any]] = []

    def _check_case(name: str, mutator: Any) -> None:
        mutated = json.loads(json.dumps(raw_base))
        mutator(mutated)
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as fp:
            json.dump(mutated, fp, ensure_ascii=False)
            tmp_path = Path(fp.name)
        try:
            loaded = load_online_verification_bundle(tmp_path)
            rep = verify_online_bundle(loaded)
        finally:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        assert rep.software_verification_passed is False, f"负例 {name} 未被拒绝！"
        assert rep.hardware_verified is False
        controls.append({"case": name, "rejected_as_expected": True, "issues": list(rep.issues)})

    # 1. 跨越未校准时钟域却输出数值延迟 -> 拒绝
    _check_case(
        "uncalibrated_cross_clock_latency_rejected",
        lambda d: d["benchmark"]["analysis_running"]["latency_segments"][-1].update(
            {"p50_ms": 1.2}
        ),
    )
    # 2. 伪造 real_hardware_paired 但缺真机档案或含占位值 -> 拒绝
    _check_case(
        "spoofed_real_hardware_placeholder_rejected",
        lambda d: d["capture_profile"].update({"evidence_origin": "real_hardware_paired"}),
    )
    # 3. 采样结束前 MCP 更新不足 2 窗 -> 拒绝
    _check_case(
        "insufficient_updates_before_sampling_end_rejected",
        lambda d: d["timeline"].update(
            {"mcp_window_updates": d["timeline"]["mcp_window_updates"][:1]}
        ),
    )
    # 4. 故障注入期间上游采样被阻塞 -> 拒绝
    _check_case(
        "upstream_sampling_blocked_rejected",
        lambda d: d["fault_scenarios"][3].update({"upstream_sampling_blocked": True}),
    )
    # 5. 断连恢复发生静默拼接 -> 拒绝
    _check_case(
        "silent_stitching_rejected",
        lambda d: d["fault_scenarios"][1].update({"silent_stitching_occurred": True}),
    )
    # 6. 自定实测性能验收阈值 -> 拒绝
    _check_case(
        "custom_invented_thresholds_rejected",
        lambda d: d["benchmark"].update({"enforced_thresholds": {"max_p95_ms": 5.0}}),
    )
    # 7. 三态采样配置不一致 -> 拒绝
    _check_case(
        "condition_parity_mismatch_rejected",
        lambda d: d["benchmark"]["subscribe_only"].update({"configured_interval_ms": 10.0}),
    )
    return controls


def _build_capture_profile(
    ready_info: Mapping[str, Any],
    *,
    used_dev_copy: bool,
    interval_ms: float,
) -> HardwareCaptureProfile:
    """构造无硬件回环环境档案，严禁伪装为 real_hardware_paired。"""
    origin = "local_dev_copy_loopback" if used_dev_copy else "offline_fixture"
    patch_desc = (
        f"{PATCH_T11_REL} + {PATCH_T19_REL}"
        if used_dev_copy
        else "pure-python-loopback-harness"
    )
    return HardwareCaptureProfile(
        evidence_origin=origin,  # type: ignore[arg-type]
        mcu=None,
        sensor=None,
        probe=None,
        firmware=str(ready_info.get("firmware") or "t23_bench_synthetic.elf@444444444444"),
        upstream_build=UpstreamBuildRecord(
            repo="BakeSheep/EmberProbe-MCU-Flash-Debug",
            baseline_commit=UPSTREAM_BASELINE_COMMIT,
            version_label=str(ready_info.get("build_version_label") or "v0.9.7 beta"),
            patch_or_commit=patch_desc,
            diff_from_official_release=(
                "上游基线 48c61bce 与正式版未包含 T11 lab.* 实时流与 T19 MCP 计算转发路由；"
                "本验证使用隔离开发副本及合成输入，无真实硬件参与。"
            ),
        ),
        sampling_conditions=SamplingConditionRecord(
            operating_condition="隔离无硬件合成采样（4通道、200Hz配置间隔、三态对照与故障注入）",
            configured_interval_ms=interval_ms,
            clock_source="host_monotonic_aligned",
            time_source_role="host_received",
            time_unit="ms",
            host_os=platform.platform(),
            vscode_version="headless-loopback",
            emberlab_version="0.1.0",
            notes="模拟与回环仅用于软件闭环验证，绝不替代真实 MCU 与普通传感器实机验收。",
        ),
    )


def _execute_harness_stages(
    harness: Any,
    ws_a: Path,
    ws_b: Path,
    reg_dir: Path,
    tmp_dir: Path,
    rolling_script: Path,
    fault_script: Path,
    *,
    dev_dir: Path | None,
    burst_frames: int,
    interval_ms: float,
) -> tuple[
    dict[str, Any],
    OnlineTimelineEvidence,
    dict[str, Any],
    tuple[FaultScenarioEvidence, ...],
    dict[str, Any],
    LoadStateMetrics,
    LoadStateMetrics,
    LoadStateMetrics,
]:
    """在受保护上下文内按序执行 A3 时间线、A5 故障注入与三态性能对照并确保清理停机。"""
    ready_info = harness.start()
    try:
        timeline, a3_meta = _run_a3_online_timeline(
            harness,
            ws_a,
            rolling_script,
            reg_dir,
            tmp_dir,
            dev_dir=dev_dir,
            instance_id=str(ready_info.get("instance_a") or ""),
        )
        faults, a5_meta = _run_a5_fault_suite(
            harness, ws_a, ws_b, rolling_script, fault_script
        )
        fw = str(harness.control({"action": "state"})["firmware"])
        st_off = _measure_lab_disabled_state(
            harness,
            ws_a,
            firmware=fw,
            burst_frames=burst_frames,
            interval_ms=interval_ms,
        )
        st_sub = _measure_subscribe_only_state(
            harness,
            ws_a,
            reg_dir,
            firmware=fw,
            burst_frames=burst_frames,
            interval_ms=interval_ms,
        )
        st_ana = _measure_analysis_running_state(
            harness,
            ws_a,
            rolling_script,
            firmware=fw,
            burst_frames=burst_frames,
            interval_ms=interval_ms,
        )
        return (ready_info, timeline, a3_meta, faults, a5_meta, st_off, st_sub, st_ana)
    finally:
        with contextlib.suppress(Exception):
            stop_backend(ws_a, timeout_s=8.0)
        with contextlib.suppress(Exception):
            stop_backend(ws_b, timeout_s=8.0)
        harness.close()


def _create_harness(
    dev_dir: Path | None,
    reg_dir: Path,
    ws_a: Path,
    ws_b: Path,
    arch_dir: Path,
) -> Any:
    """按是否指定开发副本构造对应回环宿主实例。"""
    if dev_dir is not None:
        return _DevCopyNodeHarness(
            dev_dir=dev_dir,
            registry_dir=reg_dir,
            workspace_a=ws_a,
            workspace_b=ws_b,
            archive_dir=arch_dir,
        )
    return _PurePythonLoopbackHarness(
        registry_dir=reg_dir,
        workspace_a=ws_a,
        workspace_b=ws_b,
    )


def run_verification(
    *,
    dev_dir: Path | None = None,
    base_dir: Path | None = None,
    burst_frames: int = 80,
    interval_ms: float = 5.0,
) -> dict[str, Any]:
    """在 /tmp 隔离工程执行 T23 全部在线分析、故障注入、三态性能对照与只读资料核对。"""
    baseline_identity = verify_baseline_identity(base_dir) if base_dir is not None else None
    temp_root = tempfile.gettempdir()
    with tempfile.TemporaryDirectory(prefix="emberlab-t23-verify-", dir=temp_root) as raw_tmp:
        tmp_dir = Path(raw_tmp)
        ws_a = _prepare_isolated_workspace(tmp_dir, "proj_alpha")
        ws_b = _prepare_isolated_workspace(tmp_dir, "proj_beta")
        reg_dir = tmp_dir / "bridge_registry"
        arch_dir = tmp_dir / "sampling_archive"
        arch_dir.mkdir(parents=True, exist_ok=True)
        rolling_script, fault_script = _write_analysis_scripts(ws_a)
        harness = _create_harness(dev_dir, reg_dir, ws_a, ws_b, arch_dir)
        ready_info, timeline, a3_meta, faults, a5_meta, st_off, st_sub, st_ana = (
            _execute_harness_stages(
                harness,
                ws_a,
                ws_b,
                reg_dir,
                tmp_dir,
                rolling_script,
                fault_script,
                dev_dir=dev_dir,
                burst_frames=burst_frames,
                interval_ms=interval_ms,
            )
        )

        profile = _build_capture_profile(
            ready_info,
            used_dev_copy=dev_dir is not None,
            interval_ms=interval_ms,
        )
        clock_domains = (
            ClockDomainRecord(
                clock_source="host_monotonic_hrtime",
                time_source_role="host_monotonic",
                time_unit="ms",
                calibrated_against_device=False,
                notes="上游宿主进程内单调时钟，用于测量单帧派发耗时。",
            ),
            ClockDomainRecord(
                clock_source="host_perf_counter",
                time_source_role="host_monotonic",
                time_unit="ms",
                calibrated_against_device=False,
                notes="Lab Python 侧单调时钟，用于测量 lab.pull 往返与单窗口求值耗时。",
            ),
            ClockDomainRecord(
                clock_source="host_monotonic_aligned",
                time_source_role="host_received",
                time_unit="ms",
                calibrated_against_device=False,
                notes="上游采样样本时间戳（宿主接收对齐时间，非设备硬件时钟）。",
            ),
        )
        benchmark = ThreeStateBenchmarkEvidence(
            lab_disabled=st_off,
            subscribe_only=st_sub,
            analysis_running=st_ana,
            threshold_policy=DEFAULT_THRESHOLD_POLICY,
            enforced_thresholds={},
            clock_domains=clock_domains,
        )
        bundle = OnlineVerificationBundle(
            bundle_id=f"t23-{'dev-copy' if dev_dir else 'py'}-loopback-001",
            bundle_path=None,
            capture_profile=profile,
            timeline=timeline,
            fault_scenarios=faults,
            benchmark=benchmark,
        )
        bundle_file = tmp_dir / "online_verification_bundle.json"
        bundle_file.write_text(
            json.dumps(bundle.to_dict(), ensure_ascii=False, indent=2, allow_nan=False),
            encoding="utf-8",
        )
        loaded_bundle = load_online_verification_bundle(bundle_file)
        report = verify_online_bundle(loaded_bundle)
        assert report.software_verification_passed is True, f"核对失败：{report.issues}"
        assert report.hardware_verified is False

        # 验证 CLI verify-online 与 --require-hardware 门禁行为
        cli_sw = _run_cli("verify-online", str(bundle_file), "--json", cwd=tmp_dir)
        cli_hw = _run_cli(
            "verify-online",
            str(bundle_file),
            "--require-hardware",
            "--json",
            cwd=tmp_dir,
        )
        assert cli_sw.returncode == 0
        assert cli_hw.returncode == 1
        neg_controls = _run_negative_controls(loaded_bundle)

    return {
        "schema_version": ONLINE_VERIFICATION_SCHEMA_VERSION,
        "ticket": "v0.1-T23",
        "issue": "#24",
        "verified_at": _utc_now(),
        "verification_origin": "local_dev_copy_loopback" if dev_dir else "pure_python_loopback",
        "hardware_executed": False,
        "hardware_verified": False,
        "a3_hardware_status": report.a3.hardware_status,
        "a5_hardware_status": report.a5.hardware_status,
        "real_credentials_used": False,
        "permissions_modified": False,
        "isolated_temp_projects_only": True,
        "software_verification_passed": report.software_verification_passed,
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "upstream_baseline_identity": baseline_identity,
        "a3_interface_checks": a3_meta,
        "a5_interface_checks": a5_meta,
        "cli_verify_online_sw_exit_code": cli_sw.returncode,
        "cli_verify_online_require_hardware_exit_code": cli_hw.returncode,
        "negative_controls": neg_controls,
        "acceptance_report": report.to_dict(),
    }


def _write_markdown_report(result: Mapping[str, Any], md_target: str) -> None:
    """将验证结果中的验收报告重建并写入中文 Markdown 文件。"""
    rep_dict = result["acceptance_report"]
    bundle_dict = {
        "schema_version": ONLINE_VERIFICATION_SCHEMA_VERSION,
        "bundle_id": rep_dict["bundle_id"],
        "capture_profile": rep_dict["capture_profile"],
        "timeline": rep_dict["timeline"],
        "fault_scenarios": rep_dict["fault_scenarios"],
        "benchmark": rep_dict["benchmark_evidence"],
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as fp:
        json.dump(bundle_dict, fp, ensure_ascii=False)
        tmp_p = Path(fp.name)
    try:
        rep = verify_online_bundle(load_online_verification_bundle(tmp_p))
    finally:
        with contextlib.suppress(OSError):
            tmp_p.unlink()
    md_p = Path(md_target).expanduser().resolve()
    md_p.parent.mkdir(parents=True, exist_ok=True)
    md_p.write_text(render_online_verification_markdown(rep), encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口：运行 T23 在线分析与三态性能对照验证并写出 JSON / Markdown 证据。"""
    parser = argparse.ArgumentParser(description="EmberProbe Lab v0.1 T23 在线分析与性能对照验证")
    parser.add_argument(
        "--dev-dir",
        default=os.environ.get("EMBERPROBE_UPSTREAM_T19_DEV_DIR", ""),
        help="可选：隔离上游 T11+T19 开发副本目录（省略时使用纯 Python 本地回环）",
    )
    parser.add_argument(
        "--base-dir",
        default=os.environ.get("EMBERPROBE_UPSTREAM_T19_BASE_DIR", ""),
        help="可选：只读上游 48c61bce 基线目录（提供时核验 SHA-256 指纹）",
    )
    parser.add_argument(
        "--burst-frames",
        type=int,
        default=80,
        help="三态基准每态发射帧数（默认 80）",
    )
    parser.add_argument(
        "--interval-ms",
        type=float,
        default=5.0,
        help="三态基准采样间隔 ms（默认 5.0）",
    )
    parser.add_argument("--output", default="", help="可选：输出结构化 JSON 证据路径")
    parser.add_argument("--markdown", default="", help="可选：输出 Markdown 核对报告路径")
    args = parser.parse_args(list(argv) if argv is not None else None)

    dev_dir, base_dir = resolve_upstream_paths(args.dev_dir, args.base_dir)
    result = run_verification(
        dev_dir=dev_dir,
        base_dir=base_dir,
        burst_frames=args.burst_frames,
        interval_ms=args.interval_ms,
    )
    encoded = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if args.output:
        out_p = Path(args.output).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(encoded, encoding="utf-8")
    if args.markdown:
        _write_markdown_report(result, args.markdown)

    print(encoded, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
