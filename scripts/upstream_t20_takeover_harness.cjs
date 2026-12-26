"use strict";

/**
 * 面向 v0.1 T20 任务接管联调的上游开发副本只读回环宿主。
 * 直接只读加载开发副本中的真实 AgentBridge、AgentService、createAgentRoutes、LabComputeService、
 * agentSymbolList.listSymbols、src/agent/client.js 与 src/mcp/tools.js；
 * 宿主侧以真实上游响应形状回环（无真实调试探针或 MCU）：
 * 1) 上游只读路由与 MCP 工具（variables.list 真实分页 symbols、variables.read 真实 values/partial/variableErrors、
 *    watch.list、chart.panels.list、chart.history.status、sampling.status 无 session、debug.status 含 session）
 * 2) 真实 T19 MCP Lab 计算工具（lab_status/lab_start/lab_execute/lab_results/lab_interrupt/lab_restart/lab_stop）
 * 3) 本地无硬件回环 T11 订阅路由（lab.subscribe/lab.pull/lab.unsubscribe），使用独立于 debug.status 的流 session_id
 * 全程不修改上游开发副本、不操作真实硬件、不使用真实凭据。
 */
const fs = require("fs");
const path = require("path");
const readline = require("readline");

const devDir = process.argv[2];
const registryDir = process.argv[3];
const workspaceDir = process.argv[4];
const labCommand = process.argv[5];
const labBaseArgsJson = process.argv[6] || '["mcp-dispatch"]';

if (!devDir || !registryDir || !workspaceDir || !labCommand) {
    process.stderr.write(
        "Usage: node upstream_t20_takeover_harness.cjs <devDir> <registryDir> <ws> <labCmd> [labBaseArgsJson]\n"
    );
    process.exit(2);
}

const labBaseArgs = JSON.parse(labBaseArgsJson);
const requireFromDev = (relPath) => require(path.join(devDir, relPath));
const { AgentBridge } = requireFromDev("src/agentBridge");
const { AgentService } = requireFromDev("src/services/agentService");
const { createAgentRoutes } = requireFromDev("src/services/agentRoutes");
const { LabComputeService } = requireFromDev("src/services/labComputeService");
const { listSymbols } = requireFromDev("src/services/agentSymbolList");
const { callVia } = requireFromDev("src/agent/client");
const tools = requireFromDev("src/mcp/tools");
const results = requireFromDev("src/mcp/results");
const { versionLabel } = requireFromDev("src/buildInfo");
const pkgJson = JSON.parse(fs.readFileSync(path.join(devDir, "package.json"), "utf8"));

const toolByName = new Map(tools.TOOLS.map((tool) => [tool.name, tool]));
const INSTANCE_ID = "48c61bce000000000000000000000a20";
const DEBUG_SESSION_ID = "dbg-sess-t20-up-01";
const LAB_STREAM_SESSION_ID = "lab-stream-t20-up-01";

function buildMockElfResult() {
    const symbols = [
        {
            name: "motor.speed",
            displayName: "电机转速",
            sourceFile: "src/motor.c",
            address: 0x20000100,
            size: 8,
            watchType: "float64",
            isComposite: false
        },
        {
            name: "sensor.raw_adc",
            sourceFile: "src/sensor.c",
            address: 0x20000108,
            size: 2,
            watchType: "uint16",
            isComposite: false
        }
    ];
    // 追加超过 200 个真实格式符号，覆盖真实上游 listSymbols 分页（nextStart）
    for (let i = 0; i < 205; i += 1) {
        symbols.push({
            name: `diag.reg_${String(i).padStart(3, "0")}`,
            sourceFile: "src/diag.c",
            address: 0x20001000 + i * 4,
            size: 4,
            watchType: "uint32",
            isComposite: false
        });
    }
    return {
        elf: "/tmp/t20-loopback.elf",
        symbols
    };
}

function createStreamStore() {
    let sessionId = LAB_STREAM_SESSION_ID;
    let firmware = "up-loopback-fw@1.0.0";
    let batchSeq = 9;
    let subSeq = 0;
    const subs = new Map();
    const batchesBySession = new Map([[sessionId, []]]);
    const unsubscribedIds = [];

    return {
        getSession: () => ({ sessionId, firmware }),
        getUnsubscribedIds: () => [...unsubscribedIds],
        pushSample(timestamp, value) {
            batchSeq += 1;
            const list = batchesBySession.get(sessionId) || [];
            list.push({ batchSeq, timestamp, value });
            batchesBySession.set(sessionId, list);
            return batchSeq;
        },
        subscribe(params) {
            subSeq += 1;
            const subId = `sub-t20-up-${String(subSeq).padStart(2, "0")}`;
            const list = batchesBySession.get(sessionId) || [];
            const initSeq = list.length ? list[list.length - 1].batchSeq : batchSeq;
            const initCursor = `cur:${sessionId}:rev0:seq${initSeq}`;
            subs.set(subId, { sessionId, cursor: initCursor, idx: list.length });
            return {
                interface_status: "proposed",
                subscription_id: subId,
                consumer_id: String((params && params.consumer_id) || "emberlab"),
                history_revision: 0,
                initial_cursor: initCursor,
                independent_of_chart_ui: true,
                session: {
                    session_id: sessionId,
                    source_id: "emberprobe://loopback/t20-upstream-dev",
                    source_kind: "bridge_live",
                    version: "1",
                    clock_source: "device_monotonic",
                    time_source_role: "device_sampling",
                    time_unit: "s",
                    status: "active",
                    firmware,
                    boundaries: []
                },
                channels: [
                    {
                        channel_id: "speed",
                        name: "转速",
                        variable: "motor.speed",
                        value_type: "float64",
                        unit: "rpm",
                        quantity: "angular_velocity",
                        observed_since: 0.0,
                        expected_interval: 1.0,
                        chart_visible: true,
                        available: true
                    }
                ],
                rejected_channels: []
            };
        },
        pull(params) {
            const subId = String((params && params.subscription_id) || "");
            const sub = subs.get(subId);
            if (!sub) {
                throw Object.assign(new Error("订阅不存在"), { code: "SUBSCRIPTION_NOT_FOUND" });
            }
            const list = batchesBySession.get(sub.sessionId) || [];
            const cur = String((params && params.cursor) || sub.cursor);
            if (sub.idx >= list.length) {
                return {
                    interface_status: "proposed",
                    session_id: sub.sessionId,
                    subscription_id: subId,
                    history_revision: 0,
                    cursor: cur,
                    next_cursor: cur,
                    poll_status: "timeout",
                    timed_out: true,
                    has_more: false,
                    clock_source: "device_monotonic",
                    time_source_role: "device_sampling",
                    time_unit: "s",
                    atomic_sync_guaranteed: false,
                    missing_sample_count: null,
                    batches: []
                };
            }
            const item = list[sub.idx];
            sub.idx += 1;
            const nextCur = `cur:${sub.sessionId}:rev0:seq${item.batchSeq}`;
            sub.cursor = nextCur;
            return {
                interface_status: "proposed",
                session_id: sub.sessionId,
                subscription_id: subId,
                history_revision: 0,
                cursor: cur,
                next_cursor: nextCur,
                poll_status: "batches",
                timed_out: false,
                has_more: sub.idx < list.length,
                clock_source: "device_monotonic",
                time_source_role: "device_sampling",
                time_unit: "s",
                atomic_sync_guaranteed: false,
                missing_sample_count: null,
                batches: [
                    {
                        batch_seq: item.batchSeq,
                        session_id: sub.sessionId,
                        subscription_id: subId,
                        cursor: nextCur,
                        clock_source: "device_monotonic",
                        time_source_role: "device_sampling",
                        time_unit: "s",
                        received_at: 1000.0 + item.batchSeq,
                        discontinuous: false,
                        boundary_reason: null,
                        atomic_sync_guaranteed: false,
                        samples: [
                            {
                                channel_id: "speed",
                                timestamp: item.timestamp,
                                value: item.value,
                                valid: true,
                                missing: false,
                                probe_read_at: item.timestamp - 0.001,
                                host_received_at: item.timestamp + 0.002
                            }
                        ]
                    }
                ]
            };
        },
        unsubscribe(params) {
            const subId = String((params && params.subscription_id) || "");
            subs.delete(subId);
            unsubscribedIds.push(subId);
            return { released: true, sampling_stopped: false };
        }
    };
}

function writeRegistryRecord(descriptor) {
    fs.mkdirSync(registryDir, { recursive: true });
    const record = {
        ...descriptor,
        instanceId: INSTANCE_ID,
        hostApp: "T20-Upstream-Dev-Harness",
        extensionVersion: pkgJson.version,
        primaryWorkspace: workspaceDir,
        workspaceFolders: [workspaceDir]
    };
    fs.writeFileSync(
        path.join(registryDir, `${INSTANCE_ID}.json`),
        JSON.stringify(record, null, 2),
        { mode: 0o600 }
    );
    // 在隔离测试工作区内写入本地回环指针，供经 T18 环境脱敏后的后端进程自动发现
    const pointerPath = path.join(workspaceDir, ".agents", "skills", "_emberprobe", "agent-bridge.json");
    fs.mkdirSync(path.dirname(pointerPath), { recursive: true });
    fs.writeFileSync(
        pointerPath,
        JSON.stringify(
            {
                host: descriptor.host,
                port: descriptor.port,
                token: descriptor.token,
                protocol: descriptor.protocol || 2,
                minClientProtocol: descriptor.minClientProtocol || 1,
                workspace: workspaceDir
            },
            null,
            2
        ),
        { mode: 0o600 }
    );
}

async function invokeMcpTool(toolName, args) {
    const tool = toolByName.get(toolName);
    if (!tool) {
        return results.failure(
            Object.assign(new Error(`Unknown tool: ${toolName}`), { code: "UNKNOWN_TOOL" }),
            toolName
        );
    }
    const via = {
        name: "mcp",
        client: "emberlab-t20-verifier/0.1.0",
        instance: INSTANCE_ID,
        registryDir
    };
    try {
        const request = tool.request(args || {}, { workspace: workspaceDir });
        const value = await callVia(
            via,
            workspaceDir,
            request.method,
            request.params || {},
            request.timeoutMs
        );
        const output = tool.result
            ? tool.result(value, args || {}, { workspace: workspaceDir })
            : value;
        return results.success(output);
    } catch (error) {
        return results.failure(error, tool.methods.at(-1));
    }
}

(async () => {
    const elfResult = buildMockElfResult();
    const symbolByName = new Map(elfResult.symbols.map((s) => [s.name, s]));
    const streamStore = createStreamStore();
    const auditLog = [];
    const host = {
        _commandContext: () => ({ cwd: workspaceDir }),
        _configurationSnapshot: async () => ({
            backend: "openocd",
            elf: elfResult.elf,
            interface: "cmsis-dap.cfg",
            target: "stm32f4x.cfg",
            workspace: workspaceDir
        }),
        _debugControlService: {
            status: async () => ({
                state: "running",
                paused: false,
                reason: null,
                threadId: 1,
                epoch: 0,
                session: {
                    id: DEBUG_SESSION_ID,
                    name: "T20-Loopback-Debugger",
                    workspace: workspaceDir
                },
                capabilities: { read: true, write: false },
                sessions: [
                    {
                        id: DEBUG_SESSION_ID,
                        name: "T20-Loopback-Debugger",
                        serverGroup: "",
                        targetProcessor: 0,
                        workspace: workspaceDir,
                        paused: false
                    }
                ]
            })
        },
        _agentOps: {
            listVariables: async (params) => listSymbols(elfResult, params || {}),
            readVariables: async (params) => {
                const requested = Array.isArray(params && params.variables) ? params.variables : [];
                const values = {};
                const variableErrors = [];
                for (const item of requested) {
                    const name = typeof item === "string" ? item : item && item.name;
                    if (!name) continue;
                    const sym = symbolByName.get(name);
                    if (!sym) {
                        variableErrors.push({
                            requestedName: name,
                            error: {
                                code: "VARIABLE_NOT_FOUND",
                                message: `Variable ${name} not found`
                            }
                        });
                        continue;
                    }
                    const val = name === "motor.speed" ? 125.0 : name === "sensor.raw_adc" ? 2048 : 0;
                    values[name] = {
                        requestedName: name,
                        value: val,
                        valueText: String(val),
                        type: sym.watchType,
                        address: "0x" + (Number(sym.address) >>> 0).toString(16).toUpperCase()
                    };
                }
                return {
                    source: "openocd",
                    elf: elfResult.elf,
                    firmwareConsistency: "unchecked",
                    timestamp: Date.now(),
                    values,
                    ...(variableErrors.length
                        ? {
                              warnings: ["One or more requested variables could not be resolved"],
                              partial: true,
                              variableErrors
                          }
                        : {})
                };
            },
            listWatch: async () => ({
                sidebar: [
                    { name: "motor.speed", displayName: "电机转速", type: "float64" },
                    { name: "sensor.raw_adc", type: "uint16" }
                ],
                chart: { panelId: "panel-1", variables: ["motor.speed"] }
            }),
            listLivePanels: async () => ({
                focusedPanelId: "panel-1",
                panels: [{ panelId: "panel-1", title: "Live Watch", visible: true, ready: true }]
            }),
            historyStatus: async () => ({
                panelId: "panel-1",
                historyRevision: 0,
                active: true,
                rows: 42,
                bytes: 4096,
                variables: ["motor.speed"],
                firstTimestampMs: 1000.0,
                lastTimestampMs: 5000.0,
                error: null,
                limitReached: false
            }),
            controlSampling: async () => ({
                running: true,
                mode: "standalone-sampling",
                intentEnabled: true,
                canRead: true,
                canWrite: false,
                snapshotReady: true,
                source: "openocd",
                key: "sb.sampling",
                starting: false,
                intervalMs: 50
            })
        },
        _labStreamService: {
            subscribe: async (params) => streamStore.subscribe(params),
            pull: async (params) => streamStore.pull(params),
            queryHistory: async () => ({
                interface_status: "proposed",
                session_id: streamStore.getSession().sessionId,
                subscription_id: "",
                history_revision: 0,
                clock_source: "device_monotonic",
                time_source_role: "device_sampling",
                time_unit: "s",
                earliest_available_time: null,
                latest_available_time: null,
                truncated: false,
                batches: []
            }),
            unsubscribe: async (params) => streamStore.unsubscribe(params)
        }
    };
    host._labComputeService = new LabComputeService(host, {
        workspaceProvider: () => workspaceDir,
        command: labCommand,
        baseArgs: labBaseArgs,
        env: { ...process.env, EMBERPROBE_BRIDGE_REGISTRY: registryDir }
    });
    const routes = createAgentRoutes(host, () => []);
    const agentService = new AgentService({
        Bridge: AgentBridge,
        isTrusted: () => true,
        workspaceProvider: () => workspaceDir,
        workspaceFoldersProvider: () => [workspaceDir],
        onAudit: (entry) => auditLog.push(entry),
        handlers: routes
    });
    host._agentService = agentService;

    const desc = await agentService.start();
    writeRegistryRecord(desc);
    process.stdout.write(
        `${JSON.stringify({
            ready: true,
            instance_id: INSTANCE_ID,
            debug_session_id: DEBUG_SESSION_ID,
            lab_stream_session_id: LAB_STREAM_SESSION_ID,
            package_version: pkgJson.version,
            build_version_label: versionLabel(pkgJson.version, path.join(devDir, "src")),
            port: desc.port
        })}\n`
    );

    const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
    for await (const line of rl) {
        if (!line.trim()) continue;
        try {
            const cmd = JSON.parse(line);
            let result;
            if (cmd.action === "call_tool") {
                result = await invokeMcpTool(cmd.tool, cmd.args || {});
            } else if (cmd.action === "push_sample") {
                result = { batch_seq: streamStore.pushSample(cmd.timestamp, cmd.value) };
            } else if (cmd.action === "stats") {
                result = {
                    unsubscribed_ids: streamStore.getUnsubscribedIds(),
                    audit_count: auditLog.length
                };
            } else if (cmd.action === "shutdown") {
                await agentService.stop();
                process.stdout.write(`${JSON.stringify({ ok: true, result: { stopped: true } })}\n`);
                break;
            } else {
                throw new Error(`Unknown action: ${cmd.action}`);
            }
            process.stdout.write(`${JSON.stringify({ ok: true, result })}\n`);
        } catch (error) {
            process.stdout.write(`${JSON.stringify({ ok: false, error: error.message })}\n`);
        }
    }
    process.exit(0);
})().catch((error) => {
    process.stderr.write(`${error.stack || error.message}\n`);
    process.exit(1);
});
