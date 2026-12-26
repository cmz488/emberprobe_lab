"""EmberProbe v0.1 T19 现有 MCP/Bridge 复用提交计算的本地回环联调验证脚本。

必须通过显式参数（--dev-dir / --base-dir）或环境变量
（EMBERPROBE_UPSTREAM_T19_DEV_DIR / EMBERPROBE_UPSTREAM_T19_BASE_DIR）指定隔离副本路径；
全程仅在 /tmp 隔离工程与 127.0.0.1 本地回环执行，严禁操作真实设备、真实凭据或其他工程。
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx

import emberlab
from emberlab.bridge_contract import UPSTREAM_BASELINE_COMMIT
from emberlab.kernel_backend import backend_state_path, stop_backend
from emberlab.mcp_bridge import PROPOSED_COMPUTE_BRIDGE_METHODS

REPO_ROOT = Path(__file__).resolve().parent.parent
HARNESS_PATH = REPO_ROOT / "scripts" / "upstream_t19_harness.cjs"
T11_PATCH_PATH = (
    REPO_ROOT
    / "upstream"
    / "emberprobe-48c61bce"
    / "0001-t11-lab-independent-stream-subscription.patch"
)
UPSTREAM_PATCH_DIR = REPO_ROOT / "upstream" / "emberprobe-48c61bce-t19"
PATCH_PATH = UPSTREAM_PATCH_DIR / "0002-t19-mcp-lab-compute-forwarding.patch"
BASELINE_MANIFEST_PATH = UPSTREAM_PATCH_DIR / "baseline-manifest.json"


def _sha256_file(path: Path) -> str:
    """计算指定文件的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_baseline_identity(base_dir: Path) -> dict[str, Any]:
    """核验只读基线目录确为上游 48c61bce（校验 git HEAD 与关键文件 SHA-256 指纹）。"""
    if not base_dir.is_dir():
        raise ValueError(f"上游基线目录不存在：{base_dir}")
    manifest = json.loads(BASELINE_MANIFEST_PATH.read_text(encoding="utf-8"))
    expected_commit = manifest["upstream_baseline_commit"]

    git_head: str | None = None
    if (base_dir / ".git").exists():
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=base_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or proc.stdout.strip() != expected_commit:
            raise ValueError(
                f"基线目录 git HEAD 不匹配：期望 {expected_commit}，实际 {proc.stdout.strip()!r}"
            )
        git_head = proc.stdout.strip()

    files_sha256: dict[str, str] = manifest["files_sha256"]
    for rel, expected_digest in files_sha256.items():
        target = base_dir / rel
        if not target.is_file():
            raise ValueError(f"基线目录缺少预期文件：{rel}")
        actual_digest = _sha256_file(target)
        if actual_digest != expected_digest:
            raise ValueError(
                f"基线文件 {rel} 摘要不匹配：期望 {expected_digest[:12]}，实际 {actual_digest[:12]}"
            )

    return {
        "verified": True,
        "expected_commit": expected_commit,
        "git_head": git_head,
        "verified_files_count": len(files_sha256),
    }


def resolve_upstream_paths(
    raw_dev: str | Path | None,
    raw_base: str | Path | None = None,
) -> tuple[Path, Path | None]:
    """显式解析并校验 T19 上游开发副本与可选基线路径，拒绝静默回退。"""
    dev_text = str(raw_dev or "").strip()
    if not dev_text:
        raise ValueError(
            "必须通过 --dev-dir 或环境变量 EMBERPROBE_UPSTREAM_T19_DEV_DIR 指定上游开发副本目录"
        )
    dev_dir = Path(dev_text).expanduser().resolve()
    if not (dev_dir / "package.json").is_file():
        raise ValueError(f"无效的上游开发副本目录（缺少 package.json）：{dev_dir}")
    if not (dev_dir / "src" / "services" / "labStreamService.js").is_file():
        raise ValueError(
            "开发副本缺少 src/services/labStreamService.js，"
            f"请先依次应用 T11 与 T19 补丁：{dev_dir}"
        )
    if not (dev_dir / "src" / "services" / "labComputeService.js").is_file():
        raise ValueError(
            f"开发副本缺少 src/services/labComputeService.js，请先应用 T19 补丁：{dev_dir}"
        )

    base_text = str(raw_base or "").strip()
    if not base_text:
        return dev_dir, None
    base_dir = Path(base_text).expanduser().resolve()
    if not base_dir.is_dir():
        raise ValueError(f"显式指定的上游基线目录不存在：{base_dir}")
    verify_baseline_identity(base_dir)
    return dev_dir, base_dir


def _run_upstream_node_tests(copy_dir: Path, upstream_tests: list[str]) -> None:
    """在应用补丁后的临时上游副本中运行零硬件单测套件。"""
    for rel in upstream_tests:
        proc = subprocess.run(
            ["node", str(copy_dir / rel)],
            cwd=copy_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"上游零硬件测试失败 {rel}：{proc.stderr or proc.stdout}")


def _apply_patch_checked(copy_dir: Path, patch_path: Path, label: str) -> None:
    """校验并应用单份上游补丁，冲突时立即抛出明确错误。"""
    check_proc = subprocess.run(
        ["git", "apply", "--check", str(patch_path)],
        cwd=copy_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if check_proc.returncode != 0:
        raise RuntimeError(f"{label} git apply --check 失败：{check_proc.stderr}")
    apply_proc = subprocess.run(
        ["git", "apply", str(patch_path)],
        cwd=copy_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if apply_proc.returncode != 0:
        raise RuntimeError(f"{label} git apply 失败：{apply_proc.stderr}")


def verify_patch_reproducibility(base_dir: Path) -> dict[str, Any]:
    """在 /tmp 临时副本上验证 T11 与 T19 补丁可按顺序零冲突叠加并通过上游全部零硬件测试。"""
    identity = verify_baseline_identity(base_dir)
    tmp_root = Path(tempfile.mkdtemp(prefix="emberlab-t19-repro-"))
    try:
        copy_dir = tmp_root / "ep-copy"
        shutil.copytree(
            base_dir,
            copy_dir,
            ignore=shutil.ignore_patterns(".git", "website", "media"),
        )
        _apply_patch_checked(copy_dir, T11_PATCH_PATH, "T11 补丁")
        _apply_patch_checked(copy_dir, PATCH_PATH, "T19 补丁")

        upstream_tests = [
            "test/lab-stream-service.test.js",
            "test/lab-compute-service.test.js",
            "test/agent-routes.test.js",
            "test/bridge-security.test.js",
            "test/test-helper-reuse.test.js",
        ]
        _run_upstream_node_tests(copy_dir, upstream_tests)
        return {
            "git_apply_clean": True,
            "stacked_with_t11": True,
            "patch_series": [
                str(T11_PATCH_PATH.relative_to(REPO_ROOT).as_posix()),
                str(PATCH_PATH.relative_to(REPO_ROOT).as_posix()),
            ],
            "baseline_identity": identity,
            "upstream_tests_passed": upstream_tests,
        }
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


class DevCopyMcpHarness:
    """管理 T19 上游 MCP/Bridge 无硬件回环宿主进程。"""

    def __init__(
        self,
        dev_dir: Path,
        registry_dir: Path,
        ws_a: Path,
        ws_b: Path,
        ws_uninit: Path,
    ) -> None:
        self._dev_dir = dev_dir
        self._registry_dir = registry_dir
        self._ws_a = ws_a
        self._ws_b = ws_b
        self._ws_uninit = ws_uninit
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self.ready_info: dict[str, Any] = {}

    def __enter__(self) -> DevCopyMcpHarness:
        """启动上游 MCP/Bridge 回环子进程并读取就绪端点信息。"""
        base_args_json = json.dumps(["-m", "emberlab.mcp_bridge"])
        cmd = [
            "node",
            str(HARNESS_PATH),
            str(self._dev_dir),
            str(self._registry_dir),
            str(self._ws_a),
            str(self._ws_b),
            str(self._ws_uninit),
            sys.executable,
            base_args_json,
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        assert self._proc.stdout is not None
        line = self._proc.stdout.readline()
        if not line:
            stderr = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"T19 上游回环宿主启动失败：{stderr}")
        self.ready_info = json.loads(line)
        return self

    def __exit__(self, *_exc: object) -> None:
        """关闭所有测试 Bridge 并回收宿主进程。"""
        if self._proc is None:
            return
        try:
            self.control({"action": "shutdown"})
        except Exception:
            self._proc.terminate()
        finally:
            self._proc.wait(timeout=5)
            self._proc = None

    def control(self, payload: dict[str, Any]) -> dict[str, Any]:
        """线程安全地向回环宿主发送单条控制或 MCP 工具调用指令。"""
        with self._lock:
            assert self._proc is not None and self._proc.stdin and self._proc.stdout
            self._proc.stdin.write(f"{json.dumps(payload, ensure_ascii=False)}\n")
            self._proc.stdin.flush()
            raw = self._proc.stdout.readline()
            if not raw:
                stderr = self._proc.stderr.read() if self._proc.stderr else ""
                raise RuntimeError(f"T19 上游回环宿主意外退出：{stderr}")
            parsed = json.loads(raw)
            if not parsed.get("ok"):
                raise RuntimeError(f"宿主指令执行失败：{parsed.get('error')}")
            return dict(parsed["result"])

    def call_tool(
        self,
        tool: str,
        args: dict[str, Any],
        *,
        workspace: Path,
        instance_id: str,
    ) -> dict[str, Any]:
        """经真实 EmberProbe MCP 工具目录与 Bridge 发起一次工具调用。"""
        return self.control(
            {
                "action": "call_tool",
                "tool": tool,
                "args": args,
                "workspace": str(workspace),
                "instance_id": instance_id,
            }
        )


def _call_bridge_http(
    client: httpx.Client,
    info: dict[str, Any],
    method: str,
    params: dict[str, Any] | None = None,
    *,
    token: str | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """直接经 HTTP 调用指定 Bridge，用于核验鉴权、信任与退役通道拦截。"""
    url = f"http://{info['host']}:{info['port']}/v1/call"
    req_headers = {
        "Authorization": f"Bearer {info['token'] if token is None else token}",
        "Content-Type": "application/json",
        "X-EmberProbe-Channel": "mcp",
        "X-EmberProbe-Client": "emberlab-t19-http-check",
    }
    if headers:
        req_headers.update(headers)
    resp = client.post(url, headers=req_headers, json={"method": method, "params": params or {}})
    return resp.status_code, resp.json()


def _verify_auth_catalog_and_no_lab_fallback(
    harness: DevCopyMcpHarness,
    client: httpx.Client,
    ws_a: Path,
    ws_uninit: Path,
) -> dict[str, Any]:
    """验证 MCP 工具目录、Bridge 鉴权/信任/退役通道拦截，以及未安装 Lab 时上游可用。"""
    bridges = harness.ready_info["bridges"]
    catalog = harness.control({"action": "list_tools"})
    lab_names = [item["name"] for item in catalog["lab_tools"]]
    assert lab_names == [
        "lab_status",
        "lab_start",
        "lab_execute",
        "lab_results",
        "lab_interrupt",
        "lab_restart",
        "lab_stop",
    ]

    # 错令牌、非受信任工作区、退役 skill 通道与未授权未初始化目录全部 fail-closed 拦截。
    status_401, body_401 = _call_bridge_http(
        client, bridges["project_a"], "lab.status", token="bad-token"
    )
    assert status_401 == 401 and body_401["error"]["code"] == "UNAUTHORIZED"

    status_skill, body_skill = _call_bridge_http(
        client,
        bridges["project_a"],
        "lab.status",
        headers={"X-EmberProbe-Channel": "skill"},
    )
    assert status_skill == 400 and body_skill["error"]["code"] == "AGENT_SKILLS_RETIRED"

    harness.control({"action": "set_trusted", "target": "project_a", "trusted": False})
    untrusted_res = harness.call_tool(
        "lab_status",
        {},
        workspace=ws_a,
        instance_id=bridges["project_a"]["instance_id"],
    )
    harness.control({"action": "set_trusted", "target": "project_a", "trusted": True})
    assert untrusted_res.get("isError") is True
    assert untrusted_res["structuredContent"]["error"]["code"] == "WORKSPACE_UNTRUSTED"

    unauth_res = harness.call_tool(
        "lab_execute",
        {"code": "x = 1", "autoStart": True},
        workspace=ws_uninit,
        instance_id=bridges["uninitialized"]["instance_id"],
    )
    assert unauth_res.get("isError") is True
    assert unauth_res["structuredContent"]["error"]["code"] == "PROJECT_NOT_AUTHORIZED"
    assert not (ws_uninit / "emberlab").exists()

    # 未安装 Lab 的 Bridge：lab_status 报 LAB_NOT_INSTALLED，上游工具仍可用。
    no_lab_id = bridges["no_lab"]["instance_id"]
    missing_res = harness.call_tool("lab_status", {}, workspace=ws_a, instance_id=no_lab_id)
    assert missing_res.get("isError") is True
    assert missing_res["structuredContent"]["error"]["code"] == "LAB_NOT_INSTALLED"

    cfg_res = harness.call_tool("config_get", {}, workspace=ws_a, instance_id=no_lab_id)
    assert cfg_res.get("isError") is not True
    assert cfg_res["structuredContent"]["backend"] == "openocd"

    vars_res = harness.call_tool("variables_list", {}, workspace=ws_a, instance_id=no_lab_id)
    assert vars_res.get("isError") is not True
    assert vars_res["structuredContent"]["total"] == 1

    return {
        "scenario": "auth_catalog_and_no_lab_fallback",
        "passed": True,
        "lab_tools_count": len(lab_names),
        "upstream_config_and_variables_ok_without_lab": True,
    }


def _verify_on_demand_execution_artifacts_and_human_takeover(
    harness: DevCopyMcpHarness,
    ws_a: Path,
) -> dict[str, Any]:
    """验证授权工程按需启动、片段与脚本执行、产物/异常返回及人工 CLI 接管。"""
    inst_a = harness.ready_info["bridges"]["project_a"]["instance_id"]

    before = harness.call_tool("lab_status", {}, workspace=ws_a, instance_id=inst_a)
    assert before.get("isError") is not True
    assert before["structuredContent"]["running"] is False

    # 1. 提交临时片段触发按需启动。
    snip = harness.call_tool(
        "lab_execute",
        {
            "code": "mcp_gain = 3.25\nprint('t19_snippet_ok')\nmcp_gain * 4",
            "experimentName": "t19-mcp-snippet",
        },
        workspace=ws_a,
        instance_id=inst_a,
    )
    assert snip.get("isError") is not True
    snip_data = snip["structuredContent"]
    assert snip_data["auto_started"] is True
    assert snip_data["status"] == "completed"
    assert snip_data["run_id"].startswith("run-")
    assert snip_data["execution_id"].startswith("exec-")
    assert snip_data["result_text"] == "13.0"

    # 2. 提交工程正式脚本 + 录制数据，生成自定义结果与图表产物。
    rec_copy = ws_a / "emberlab" / "recorded_temp.json"
    shutil.copyfile(emberlab.sample_recording_path(), rec_copy)
    script_path = ws_a / "emberlab" / "scripts" / "t19_formal.py"
    script_path.write_text(
        "import matplotlib.pyplot as plt\n"
        "assert 'mcp_gain' in globals()\n"
        "dataset = emberlab_ctx.load_recording()\n"
        "factor = float(emberlab_ctx.config['factor'])\n"
        "computed_val = mcp_gain * factor\n"
        "fig, ax = plt.subplots()\n"
        "ax.plot([0, 1], [0, computed_val])\n"
        "emberlab_ctx.save_figure(fig, 't19_curve.png', title='T19 Curve')\n"
        "emberlab_ctx.record_result(\n"
        "    {'computed_val': computed_val, 'dataset_id': dataset.dataset_id}\n"
        ")\n"
        "print(f't19_script_done={computed_val:.2f}')\n",
        encoding="utf-8",
    )
    script_res = harness.call_tool(
        "lab_execute",
        {
            "scriptPath": "emberlab/scripts/t19_formal.py",
            "inputPath": "emberlab/recorded_temp.json",
            "config": {"factor": 2.0},
            "experimentName": "t19-mcp-script",
        },
        workspace=ws_a,
        instance_id=inst_a,
    )
    assert script_res.get("isError") is not True
    script_data = script_res["structuredContent"]
    assert script_data["auto_started"] is False
    assert script_data["status"] == "completed"
    assert script_data["custom_result"]["computed_val"] == 6.5
    assert script_data["input"]["present"] is True
    assert len(script_data["artifacts"]["figures"]) == 1

    # 3. 人工无 AI 通过共享内核读取 MCP 提交留下的交互变量（A4 接管）。
    with emberlab.connect_kernel(ws_a) as human_client:
        chk = human_client.execute("print(f'human_reads={computed_val:.2f}')")
    assert chk.status == "ok" and chk.stdout.strip() == "human_reads=6.50"

    # 4. 提交报错代码，返回可追踪 run_id、artifacts 与结构化异常。
    err_res = harness.call_tool(
        "lab_execute",
        {"code": "1 / 0", "experimentName": "t19-mcp-error"},
        workspace=ws_a,
        instance_id=inst_a,
    )
    assert err_res.get("isError") is not True
    err_data = err_res["structuredContent"]
    assert err_data["status"] == "failed"
    assert err_data["error"]["ename"] == "ZeroDivisionError"

    # 5. 通过 lab_results 读取列表与单次运行详情。
    listed = harness.call_tool("lab_results", {"limit": 10}, workspace=ws_a, instance_id=inst_a)
    assert listed.get("isError") is not True
    assert listed["structuredContent"]["total_count"] >= 3

    detail = harness.call_tool(
        "lab_results",
        {"runId": script_data["run_id"]},
        workspace=ws_a,
        instance_id=inst_a,
    )
    assert detail.get("isError") is not True
    assert detail["structuredContent"]["run_id"] == script_data["run_id"]

    # 6. 校验越界脚本被拒。
    outside_res = harness.call_tool(
        "lab_execute",
        {"scriptPath": "../outside_forbidden.py"},
        workspace=ws_a,
        instance_id=inst_a,
    )
    assert outside_res.get("isError") is True
    assert outside_res["structuredContent"]["error"]["code"] == "SCRIPT_OUT_OF_WORKSPACE"

    return {
        "scenario": "on_demand_execution_artifacts_and_human_takeover",
        "passed": True,
        "snippet_run_id": snip_data["run_id"],
        "script_run_id": script_data["run_id"],
        "error_run_id": err_data["run_id"],
        "human_shared_kernel_verified": True,
    }


def _verify_two_project_isolation(
    harness: DevCopyMcpHarness,
    client: httpx.Client,
    ws_a: Path,
    ws_b: Path,
) -> dict[str, Any]:
    """验证中断、重置与关闭仅影响选中工程，另一工程变量、内核与运行态零受扰。"""
    bridges = harness.ready_info["bridges"]
    inst_a = bridges["project_a"]["instance_id"]
    inst_b = bridges["project_b"]["instance_id"]

    # 启动工程 B 并写入独立变量。
    b_init = harness.call_tool(
        "lab_execute",
        {"code": "project_tag = 'BETA_ONLY'\nproject_tag"},
        workspace=ws_b,
        instance_id=inst_b,
    )
    assert b_init.get("isError") is not True
    b_status_before = harness.call_tool("lab_status", {}, workspace=ws_b, instance_id=inst_b)[
        "structuredContent"
    ]

    # 在工程 A 发起长计算（走直接 HTTP 避免占用单行 stdin 锁），再经 MCP 中断工程 A。
    long_result: dict[str, Any] = {}

    def _run_long_a() -> None:
        _, body = _call_bridge_http(
            client,
            bridges["project_a"],
            "lab.execute",
            {"code": "import time\ntime.sleep(30)\n", "timeoutSeconds": 30},
        )
        long_result["body"] = body

    worker = threading.Thread(target=_run_long_a, daemon=True)
    worker.start()

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        st_a = harness.call_tool("lab_status", {}, workspace=ws_a, instance_id=inst_a)[
            "structuredContent"
        ]
        if st_a["kernel_state"] == "busy":
            break
        time.sleep(0.1)
    assert st_a["kernel_state"] == "busy"

    intr_a = harness.call_tool("lab_interrupt", {}, workspace=ws_a, instance_id=inst_a)
    assert intr_a.get("isError") is not True
    assert intr_a["structuredContent"]["interrupted"] is True
    worker.join(timeout=15.0)
    assert long_result["body"]["ok"] is True
    assert long_result["body"]["result"]["status"] == "interrupted"

    # 重置工程 A Kernel：A 代次递增且变量清空；B 保持原代次、原 PID 与原变量。
    rst_a = harness.call_tool("lab_restart", {}, workspace=ws_a, instance_id=inst_a)
    assert rst_a.get("isError") is not True
    assert rst_a["structuredContent"]["kernel_generation"] == 2

    b_check_after_rst = harness.call_tool(
        "lab_execute",
        {"code": "project_tag"},
        workspace=ws_b,
        instance_id=inst_b,
    )
    assert b_check_after_rst.get("isError") is not True
    assert b_check_after_rst["structuredContent"]["result_text"] == "'BETA_ONLY'"
    assert b_check_after_rst["structuredContent"]["kernel_generation"] == 1

    # 关闭工程 A 后端：A 停机且状态文件清理；B 仍存活且可继续执行；A 离线仍可查 lab_results。
    stop_a = harness.call_tool("lab_stop", {}, workspace=ws_a, instance_id=inst_a)
    assert stop_a.get("isError") is not True
    assert stop_a["structuredContent"]["state"] == "stopped"
    assert not backend_state_path(ws_a).exists()

    offline_a = harness.call_tool("lab_results", {"limit": 5}, workspace=ws_a, instance_id=inst_a)
    assert offline_a.get("isError") is not True
    assert offline_a["structuredContent"]["total_count"] >= 3

    b_status_after = harness.call_tool("lab_status", {}, workspace=ws_b, instance_id=inst_b)[
        "structuredContent"
    ]
    assert b_status_after["running"] is True
    assert b_status_after["kernel_pid"] == b_status_before["kernel_pid"]

    # 校验审计日志未记录敏感代码或令牌。
    audit_a = harness.control({"action": "audit_log", "target": "project_a"})
    audit_dump = json.dumps(audit_a, ensure_ascii=False)
    assert "mcp_gain" not in audit_dump
    assert bridges["project_a"]["token"] not in audit_dump

    # 清理工程 B 后端。
    stop_b = harness.call_tool("lab_stop", {}, workspace=ws_b, instance_id=inst_b)
    assert stop_b.get("isError") is not True

    return {
        "scenario": "two_project_interrupt_restart_stop_isolation",
        "passed": True,
        "project_a_interrupted_only": True,
        "project_a_restarted_generation": rst_a["structuredContent"]["kernel_generation"],
        "project_b_preserved_after_a_stop": True,
        "project_a_offline_results_readable": True,
    }


def _cleanup_verification_workspaces(tmp_root: Path, workspaces: tuple[Path, ...]) -> None:
    """安全停止验证期间启动的隔离工程后端并删除临时目录。"""
    for ws in workspaces:
        with contextlib.suppress(Exception):
            stop_backend(ws, timeout_s=8.0)
    shutil.rmtree(tmp_root, ignore_errors=True)


def run_verification(dev_dir: Path, base_dir: Path | None = None) -> dict[str, Any]:
    """运行完整 T19 上游开发副本回环验证并返回结构化证据报告。"""
    tmp_root = Path(tempfile.mkdtemp(prefix="emberlab-t19-verify-"))
    registry_dir = tmp_root / "registry"
    ws_a = tmp_root / "proj_alpha"
    ws_b = tmp_root / "proj_beta"
    ws_uninit = tmp_root / "proj_uninitialized"
    ws_a.mkdir(parents=True)
    ws_b.mkdir(parents=True)
    ws_uninit.mkdir(parents=True)
    emberlab.init_project(ws_a)
    emberlab.init_project(ws_b)

    try:
        with (
            DevCopyMcpHarness(dev_dir, registry_dir, ws_a, ws_b, ws_uninit) as harness,
            httpx.Client(trust_env=False, timeout=45.0) as client,
        ):
            scenarios = [
                _verify_auth_catalog_and_no_lab_fallback(harness, client, ws_a, ws_uninit),
                _verify_on_demand_execution_artifacts_and_human_takeover(harness, ws_a),
                _verify_two_project_isolation(harness, client, ws_a, ws_b),
            ]
            build_info = {
                "upstream_baseline_commit": UPSTREAM_BASELINE_COMMIT,
                "package_version": harness.ready_info["package_version"],
                "build_version_label": harness.ready_info["build_version_label"],
                "patch_file": str(PATCH_PATH.relative_to(REPO_ROOT).as_posix()),
                "compute_bridge_methods": list(PROPOSED_COMPUTE_BRIDGE_METHODS),
            }
        repro = verify_patch_reproducibility(base_dir) if base_dir is not None else None
        return {
            "ticket": "v0.1-T19",
            "issue": "#20",
            "verification_origin": "local_dev_copy_loopback",
            "hardware_executed": False,
            "hardware_verified": False,
            "real_credentials_used": False,
            "permissions_modified": False,
            "build_info": build_info,
            "scenarios": scenarios,
            "patch_reproducibility": repro,
        }
    finally:
        _cleanup_verification_workspaces(tmp_root, (ws_a, ws_b))


def main(argv: list[str] | None = None) -> int:
    """命令行入口：运行 T19 本地开发副本回环验证并可选写入 JSON 证据文件。"""
    parser = argparse.ArgumentParser(description="v0.1 T19 上游 MCP/Bridge 本地回环联调验证")
    parser.add_argument(
        "--dev-dir",
        default=os.environ.get("EMBERPROBE_UPSTREAM_T19_DEV_DIR", ""),
        help="已应用 T19 补丁的 EmberProbe 隔离开发副本目录",
    )
    parser.add_argument(
        "--base-dir",
        default=os.environ.get("EMBERPROBE_UPSTREAM_T19_BASE_DIR", ""),
        help="可选：只读 48c61bce 上游基线目录，用于校验指纹与补丁复现性",
    )
    parser.add_argument("--output", default="", help="可选：写入结构化验证证据 JSON 文件路径")
    args = parser.parse_args(argv)

    dev_dir, base_dir = resolve_upstream_paths(args.dev_dir, args.base_dir or None)
    report = run_verification(dev_dir, base_dir)
    rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        out_path = Path(args.output).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
