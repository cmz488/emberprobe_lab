"use strict";

/**
 * 面向 v0.1 T23 在线分析时间线、故障注入与三态性能对照的上游开发副本只读回环宿主。
 * 直接只读加载 T11+T19 叠加开发副本中的真实 AgentBridge、AgentService、createAgentRoutes、
 * AgentOperations、LiveWatchController、LiveWatchService、SamplingCoordinator、SamplingArchive、
 * ChartHistoryFeed、LabStreamService、LabComputeService、src/agent/client.js 与 src/mcp/tools.js。
 * 仅使用内存 ELF 符号与无硬件合成帧，不调用真实探针/MCU、不使用真实凭据、不修改外部开发副本。
 */
const fs = require("fs");
const os = require("os");
const path = require("path");
const readline = require("readline");

const devDir = process.argv[2];
const registryDir = process.argv[3];
const workspaceA = process.argv[4];
const workspaceB = process.argv[5];
const archiveDir = process.argv[6];
const labCommand = process.argv[7];
const labBaseArgsJson = process.argv[8] || '["mcp-dispatch"]';

if (!devDir || !registryDir || !workspaceA || !workspaceB || !archiveDir || !labCommand) {
    process.stderr.write(
        "Usage: node upstream_t23_online_harness.cjs <devDir> <regDir> <wsA> <wsB> <archiveDir> <labCmd> [labBaseArgsJson]\n"
    );
    process.exit(2);
}

const labBaseArgs = JSON.parse(labBaseArgsJson);
const requireFromDev = (relPath) => require(path.join(devDir, relPath));
const { AgentBridge } = requireFromDev("src/agentBridge");
const { AgentService } = requireFromDev("src/services/agentService");
const { createAgentRoutes } = requireFromDev("src/services/agentRoutes");
const { AgentOperations } = requireFromDev("src/services/agentOperations");
const { LiveWatchController } = requireFromDev("src/services/liveWatchController");
const { LiveWatchService } = requireFromDev("src/services/liveWatchService");
const { SamplingCoordinator } = requireFromDev("src/services/samplingCoordinator");
const { SamplingArchive } = requireFromDev("src/services/samplingArchive");
const { ChartHistoryFeed } = requireFromDev("src/services/chartHistoryFeed");
const { LabStreamService } = requireFromDev("src/services/labStreamService");
const { LabComputeService } = requireFromDev("src/services/labComputeService");
const { ProbeCoordinator } = requireFromDev("src/probeCoordinator");
const { CACHE_KEYS } = requireFromDev("src/cacheKeys");
const elfSymbols = requireFromDev("src/elfSymbols");
const { callVia } = requireFromDev("src/agent/client");
const tools = requireFromDev("src/mcp/tools");
const results = requireFromDev("src/mcp/results");
const { versionLabel } = requireFromDev("src/buildInfo");
const pkgJson = JSON.parse(fs.readFileSync(path.join(devDir, "package.json"), "utf8"));

const toolByName = new Map(tools.TOOLS.map((tool) => [tool.name, tool]));
const INSTANCE_A = "48c61bce000000000000000000000a23";
const INSTANCE_B = "48c61bce000000000000000000000b23";
const DEBUG_SESSION_ID = "dbg-sess-t23-loopback-01";

function encodeScalarBytes(type, value) {
    if (type === "f32") {
        const buf = Buffer.alloc(4);
        buf.writeFloatLE(value, 0);
        return buf;
    }
    if (type === "u32") {
        const buf = Buffer.alloc(4);
        buf.writeUInt32LE(value >>> 0, 0);
        return buf;
    }
    if (type === "u8") {
        return Buffer.from([value & 0xff]);
    }
    throw new Error(`Unsupported synthetic sample type: ${type}`);
}

function summarizeQuantiles(values) {
    if (!values.length) {
        return { sample_count: 0, min_ms: null, p50_ms: null, p95_ms: null, p99_ms: null, max_ms: null };
    }
    const sorted = [...values].sort((a, b) => a - b);
    const pick = (q) => {
        const idx = Math.min(sorted.length - 1, Math.max(0, Math.ceil(q * sorted.length) - 1));
        return Number(sorted[idx].toFixed(4));
    };
    return {
        sample_count: sorted.length,
        min_ms: Number(sorted[0].toFixed(4)),
        p50_ms: pick(0.5),
        p95_ms: pick(0.95),
        p99_ms: pick(0.99),
        max_ms: Number(sorted[sorted.length - 1].toFixed(4))
    };
}

class SyntheticSamplingSession {
    constructor(options, handlers) {
        this.options = options;
        this.handlers = handlers;
        this.stopped = false;
        this.samplingEnabled = false;
        this.capabilities = { batchedFrames: true, write: false };
        this.lastPlan = null;
    }
    setSamplingPlan(plan) {
        this.lastPlan = plan;
    }
    setWatch(items) {
        this.lastWatch = items;
    }
    setIntervalMs(value) {
        this.intervalMs = value;
    }
    setSamplingEnabled(value) {
        this.samplingEnabled = Boolean(value);
        return this.samplingEnabled;
    }
    async start() {}
    async stop() {
        this.stopped = true;
        return true;
    }
}

function writeRegistryAndPointer(instanceId, workspaceDir, descriptor) {
    fs.mkdirSync(registryDir, { recursive: true });
    const record = {
        ...descriptor,
        instanceId,
        hostApp: "T23-Upstream-Online-Harness",
        extensionVersion: pkgJson.version,
        primaryWorkspace: workspaceDir,
        workspaceFolders: [workspaceDir]
    };
    fs.writeFileSync(path.join(registryDir, `${instanceId}.json`), JSON.stringify(record, null, 2), {
        mode: 0o600
    });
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

function createPrimaryHost(workspaceDir) {
    const elfData = {
        elf: { path: "/tmp/t23_bench_synthetic.elf", sha256: "44444444444444444444444444444444" },
        memory: { sections: [{ name: ".bss", addr: 0x20000000, size: 0x1000, flags: 3, type: 8 }] },
        symbols: [
            { name: "motor_speed", address: 0x20000000, size: 4, watchType: "f32" },
            { name: "hidden_curve_var", address: 0x20000008, size: 4, watchType: "u32" },
            { name: "motor_current", address: 0x20000004, size: 4, watchType: "f32" },
            { name: "fault_flag", address: 0x2000000c, size: 1, watchType: "u8", isBoolean: true }
        ]
    };
    const typeByName = new Map(elfData.symbols.map((sym) => [sym.name, sym.watchType]));
    const watchLists = new Map([
        [
            CACHE_KEYS.watchList,
            [
                { name: "motor_speed", address: 0x20000000, size: 4, type: "f32" },
                { name: "hidden_curve_var", address: 0x20000008, size: 4, type: "u32" }
            ]
        ],
        [CACHE_KEYS.sidebarWatchList, []]
    ]);
    const curveVisibility = new Map([[CACHE_KEYS.watchList, { hidden_curve_var: true }]]);
    const storage = new Map([
        [CACHE_KEYS.debugger, "cmsis-dap.cfg"],
        [CACHE_KEYS.mcuCore, "stm32f4x.cfg"]
    ]);
    const sessions = [];
    const auditLog = [];
    const unsubscribedIds = [];
    let panelUpdates = 0;

    const createPanel = () => ({
        panelId: 1,
        watchKey: CACHE_KEYS.watchList,
        ready: true,
        disposed: false,
        panel: { title: "Live Watch #1", visible: true },
        latestSamples: new Map(),
        historyRevision: 0,
        post: () => {
            panelUpdates += 1;
        }
    });
    let panelEntry = createPanel();
    const samplingArchive = new SamplingArchive({ rootDir: archiveDir });
    const mockVscode = {
        window: { tabGroups: { all: [] } },
        workspace: { getConfiguration: () => ({ get: (_k, d) => d }) }
    };

    const host = {
        _context: {
            workspaceState: {
                get: (key, fallback) => (storage.has(key) ? storage.get(key) : fallback),
                update: async (key, value) => storage.set(key, value)
            }
        },
        _probeCoordinator: new ProbeCoordinator(),
        _samplingCoordinator: new SamplingCoordinator(),
        _liveWatchService: new LiveWatchService(elfSymbols),
        _debugBridge: {
            hasSession: false,
            hasAnySession: false,
            setIntent() {},
            status: () => ({ mode: "stopped", canRead: false }),
            agentStatus: () => ({
                state: "running",
                paused: false,
                reason: null,
                threadId: 1,
                epoch: 0,
                session: { id: DEBUG_SESSION_ID, name: "T23-Loopback-Debugger", workspace: workspaceDir },
                capabilities: { read: true, write: false },
                sessions: []
            })
        },
        _debugControlService: {
            status: async () => ({
                state: "running",
                paused: false,
                reason: null,
                threadId: 1,
                epoch: 0,
                session: { id: DEBUG_SESSION_ID, name: "T23-Loopback-Debugger", workspace: workspaceDir },
                capabilities: { read: true, write: false },
                sessions: []
            })
        },
        debugLaunch: { managedServer: null, starting: false, commandPending: false, liveSession: () => null },
        _livePanels: new Map([[1, panelEntry]]),
        _focusedLivePanel: () => (panelEntry.disposed ? null : panelEntry),
        _samplingArchive: samplingArchive,
        _elfService: { cache: elfData },
        _samplingConfiguration: {
            assertAvailable: () => {},
            currentGeneration: () => 1,
            assertGeneration: () => {}
        },
        _backendRouter: {
            assertAvailable: () => {},
            requireOperation: () => ({
                backend: { id: "openocd" },
                generation: 1,
                isOverlay: false,
                facet: {
                    prepareOptions: async () => ({ backend: "openocd", intervalMs: 5 }),
                    createSession: (opts, handlers) => {
                        const s = new SyntheticSamplingSession(opts, handlers);
                        sessions.push(s);
                        return s;
                    }
                }
            }),
            assertOperationCurrent: () => {},
            assertGeneration: () => {},
            canKeepSamplingSession: () => true,
            shouldUpgradeSamplingSession: () => false,
            getBackend: () => ({ id: "openocd", displayName: "OpenOCD" }),
            activeBackend: () => ({ id: "openocd" })
        },
        _configurationSnapshot: async () => ({
            backend: "openocd",
            elf: elfData.elf.path,
            interface: "cmsis-dap.cfg",
            target: "stm32f4x.cfg",
            workspace: workspaceDir
        }),
        _commandContext: () => ({ cwd: workspaceDir }),
        _debugSamplingScope: (watchKey) => watchKey,
        _scalarWatchList: (key) => watchLists.get(key) || [],
        _curveVisibility: (key) => curveVisibility.get(key) || null,
        _runtimeExpansions: () => ({}),
        _variableDisplayName: (item) => item.name,
        _postLive: () => {},
        _postConsumerStatuses: () => {},
        _postProbeOperationStatus: () => {},
        _samplingArchiveBudget: () => null,
        _t: (key) => key,
        readElfSymbols: () => elfData
    };

    host._historyFeed = new ChartHistoryFeed(host);
    host._sampling = new LiveWatchController(host, { vscode: mockVscode, frequencyHz: 200 });
    host._labStreamService = new LabStreamService(host, {
        maxSubscriptions: 8,
        maxBatchesPerSubscription: 512,
        defaultTimeoutMs: 120
    });
    const origUnsub = host._labStreamService.unsubscribe.bind(host._labStreamService);
    const lastAckedSeqBySub = new Map();
    const origPull = host._labStreamService.pull.bind(host._labStreamService);
    host._labStreamService.pull = async (params, context) => {
        const res = await origPull(params, context);
        const subId = res?.subscription_id || params?.subscription_id;
        const match = typeof res?.next_cursor === "string" ? /:seq(\d+)$/.exec(res.next_cursor) : null;
        if (subId && match) {
            const seq = Number(match[1]);
            const prev = lastAckedSeqBySub.get(subId) || 0;
            if (seq > prev) lastAckedSeqBySub.set(subId, seq);
        }
        return res;
    };
    host._labStreamService.unsubscribe = async (params) => {
        const res = await origUnsub(params);
        if (params?.subscription_id) {
            lastAckedSeqBySub.delete(String(params.subscription_id));
            unsubscribedIds.push(String(params.subscription_id));
        }
        return res;
    };
    host._labComputeService = new LabComputeService(host, {
        workspaceProvider: () => workspaceDir,
        command: labCommand,
        baseArgs: labBaseArgs,
        env: { ...process.env, EMBERPROBE_BRIDGE_REGISTRY: registryDir }
    });
    host._agentOps = new AgentOperations(host, { vscode: mockVscode, ManagedOpenOcdSession: null });
    const origReadVars = host._agentOps.readVariables.bind(host._agentOps);
    host._agentOps.readVariables = async (params) => {
        try {
            return await origReadVars(params);
        } catch {
            const values = {};
            for (const sym of elfData.symbols) {
                values[sym.name] = {
                    requestedName: sym.name,
                    value: sym.watchType === "f32" ? 120.0 : 1,
                    valueText: sym.watchType === "f32" ? "120" : "1",
                    type: sym.watchType,
                    address: "0x" + (Number(sym.address) >>> 0).toString(16).toUpperCase()
                };
            }
            return {
                source: "openocd",
                elf: elfData.elf.path,
                firmwareConsistency: "unchecked",
                timestamp: Date.now(),
                values
            };
        }
    };

    const routes = createAgentRoutes(host, () => []);
    host._agentService = new AgentService({
        Bridge: AgentBridge,
        isTrusted: () => true,
        workspaceProvider: () => workspaceDir,
        workspaceFoldersProvider: () => [workspaceDir],
        onAudit: (entry) => auditLog.push(entry),
        handlers: routes
    });

    const emitSamples = (samples, t) => {
        const session = sessions.at(-1);
        const raw = samples.map((item) => ({
            name: item.name,
            bytes: encodeScalarBytes(typeByName.get(item.name), item.value),
            t: item.t ?? t
        }));
        const t0 = process.hrtime.bigint();
        session.handlers.onSample(raw, t);
        const t1 = process.hrtime.bigint();
        return Number(t1 - t0) / 1e6;
    };

    const subscriptionTelemetry = () => {
        let activeCount = 0;
        let evictedTotal = 0;
        let maxUnreadDepth = 0;
        let maxRetainedDepth = 0;
        for (const sub of host._labStreamService.subscriptions.values()) {
            evictedTotal += sub.evictedCount || 0;
            if (sub.ended || sub.historyCleared || sub.sessionChanged) continue;
            activeCount += 1;
            maxRetainedDepth = Math.max(maxRetainedDepth, sub.batches.length);
            const acked = lastAckedSeqBySub.get(sub.subscriptionId) || 0;
            const unread = Math.max(0, (sub.lastSeq || 0) - acked);
            maxUnreadDepth = Math.max(maxUnreadDepth, unread);
        }
        return {
            active_subscriptions: activeCount,
            evicted_total: evictedTotal,
            current_max_buffer_depth: maxUnreadDepth,
            current_retained_buffer_depth: maxRetainedDepth
        };
    };

    const snapshotState = () => {
        const session = sessions.at(-1);
        const arch = samplingArchive.status(CACHE_KEYS.watchList);
        const subStats = subscriptionTelemetry();
        return {
            now_ms: Date.now(),
            session_id: host._labStreamService.sessionId,
            firmware: host._labStreamService._firmwareIdentity(),
            panel_count: host._livePanels.size,
            panel_updates: panelUpdates,
            sampling_running: host._sampling.running,
            session_stopped: session ? session.stopped : null,
            backpressured: host._samplingCoordinator.backpressured,
            archive_rows: arch.rows,
            active_subscription_count: subStats.active_subscriptions,
            subscription_evicted_total: subStats.evicted_total,
            subscription_max_buffer_depth: subStats.current_max_buffer_depth,
            unsubscribed_ids: [...unsubscribedIds],
            rss_mb: Number((process.memoryUsage().rss / (1024 * 1024)).toFixed(4)),
            audit_log_count: auditLog.length
        };
    };

    return {
        host,
        samplingArchive,
        emitSamples,
        snapshotState,
        subscriptionTelemetry,
        closePanel: async () => {
            panelEntry.disposed = true;
            if (panelEntry._batchTimer) clearTimeout(panelEntry._batchTimer);
            host._livePanels.delete(1);
            host._sampling.invalidateConsumerTypes();
            await host._sampling.refreshSamplingPlan();
        },
        reopenPanel: async () => {
            panelEntry = createPanel();
            host._livePanels.set(1, panelEntry);
            host._sampling.invalidateConsumerTypes();
            await host._sampling.refreshSamplingPlan();
        },
        changeElf: (sha256) => {
            elfData.elf = { ...elfData.elf, sha256 };
            host._labStreamService.notifyElfChanged(sha256);
        },
        switchSession: (reason) => {
            host._labStreamService.notifySessionChanged(reason || "session_changed");
        },
        runBurst: async (cmd) => {
            const count = Number(cmd.count || 60);
            const intervalMs = Number(cmd.interval_ms || 5);
            const startIdx = Number(cmd.start_index || 0);
            const baseTimeMs = Number(cmd.base_time_ms || Date.now());
            const deliveryLatencies = [];
            const archBefore = samplingArchive.status(CACHE_KEYS.watchList).rows;
            const subBefore = subscriptionTelemetry();
            let maxDepthSeen = subBefore.current_max_buffer_depth;
            let peakRssBytes = process.memoryUsage().rss;
            const cpuBefore = process.cpuUsage();
            const wallStartNs = process.hrtime.bigint();

            for (let i = 0; i < count; i += 1) {
                const idx = startIdx + i;
                const sampleT = baseTimeMs + i * intervalMs;
                const speedVal = 1200.0 + 40.0 * Math.sin(idx * 0.25);
                const currVal = 1.5 + 0.35 * Math.cos(idx * 0.2);
                const latMs = emitSamples(
                    [
                        { name: "motor_speed", value: speedVal },
                        { name: "hidden_curve_var", value: 100 + idx },
                        { name: "motor_current", value: currVal },
                        { name: "fault_flag", value: idx % 17 === 0 ? 1 : 0 }
                    ],
                    sampleT
                );
                deliveryLatencies.push(latMs);
                const curStats = subscriptionTelemetry();
                if (curStats.current_max_buffer_depth > maxDepthSeen) {
                    maxDepthSeen = curStats.current_max_buffer_depth;
                }
                const curRss = process.memoryUsage().rss;
                if (curRss > peakRssBytes) peakRssBytes = curRss;
                if (intervalMs > 0 && i + 1 < count) {
                    await new Promise((resolve) => setTimeout(resolve, intervalMs));
                }
            }
            await samplingArchive.flush();
            const wallEndNs = process.hrtime.bigint();
            const cpuDelta = process.cpuUsage(cpuBefore);
            const subAfter = subscriptionTelemetry();
            const archAfter = samplingArchive.status(CACHE_KEYS.watchList).rows;
            const durationS = Math.max(1e-6, Number(wallEndNs - wallStartNs) / 1e9);
            const cpuTimeS = (cpuDelta.user + cpuDelta.system) / 1e6;
            const emittedSamples = count * 4;
            return {
                frames_emitted: count,
                samples_emitted: emittedSamples,
                duration_s: Number(durationS.toFixed(6)),
                effective_throughput_sps: Number((emittedSamples / durationS).toFixed(4)),
                archive_rows_written: Math.max(0, archAfter - archBefore),
                sampling_running: host._sampling.running,
                backpressured: host._samplingCoordinator.backpressured,
                backlog_max_depth: maxDepthSeen,
                evicted_batches_delta: Math.max(0, subAfter.evicted_total - subBefore.evicted_total),
                upstream_rss_mb_peak: Number((peakRssBytes / (1024 * 1024)).toFixed(4)),
                upstream_cpu_time_s: Number(cpuTimeS.toFixed(6)),
                upstream_cpu_percent: Number(((cpuTimeS / durationS) * 100.0).toFixed(4)),
                frame_delivery_latency: summarizeQuantiles(deliveryLatencies),
                last_sample_time_ms: baseTimeMs + (count - 1) * intervalMs
            };
        }
    };
}

function createSecondaryHost(workspaceDir) {
    const host = {
        _commandContext: () => ({ cwd: workspaceDir }),
        _configurationSnapshot: async () => ({
            backend: "openocd",
            elf: "/tmp/t23_secondary.elf",
            workspace: workspaceDir
        })
    };
    host._labComputeService = new LabComputeService(host, {
        workspaceProvider: () => workspaceDir,
        command: labCommand,
        baseArgs: labBaseArgs,
        env: { ...process.env, EMBERPROBE_BRIDGE_REGISTRY: registryDir }
    });
    const routes = createAgentRoutes(host, () => []);
    host._agentService = new AgentService({
        Bridge: AgentBridge,
        isTrusted: () => true,
        workspaceProvider: () => workspaceDir,
        workspaceFoldersProvider: () => [workspaceDir],
        onAudit: () => {},
        handlers: routes
    });
    return { host };
}

async function invokeMcpTool(toolName, args, targetWorkspace, instanceId) {
    const tool = toolByName.get(toolName);
    if (!tool) {
        return results.failure(
            Object.assign(new Error(`Unknown tool: ${toolName}`), { code: "UNKNOWN_TOOL" }),
            toolName
        );
    }
    const via = {
        name: "mcp",
        client: "emberlab-t23-verifier/0.1.0",
        instance: instanceId,
        registryDir
    };
    try {
        const request = tool.request(args || {}, { workspace: targetWorkspace });
        const value = await callVia(via, targetWorkspace, request.method, request.params || {}, request.timeoutMs);
        const output = tool.result ? tool.result(value, args || {}, { workspace: targetWorkspace }) : value;
        return results.success(output);
    } catch (error) {
        return results.failure(error, tool.methods.at(-1));
    }
}

(async () => {
    const primary = createPrimaryHost(workspaceA);
    const secondary = createSecondaryHost(workspaceB);
    await primary.samplingArchive.ready;
    const descA = await primary.host._agentService.start();
    const descB = await secondary.host._agentService.start();
    writeRegistryAndPointer(INSTANCE_A, workspaceA, descA);
    writeRegistryAndPointer(INSTANCE_B, workspaceB, descB);

    process.stdout.write(
        `${JSON.stringify({
            ready: true,
            package_version: pkgJson.version,
            build_version_label: versionLabel(pkgJson.version, path.join(devDir, "src")),
            instance_a: INSTANCE_A,
            instance_b: INSTANCE_B,
            port_a: descA.port,
            port_b: descB.port,
            debug_session_id: DEBUG_SESSION_ID,
            firmware: primary.host._labStreamService._firmwareIdentity()
        })}\n`
    );

    const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
    for await (const line of rl) {
        if (!line.trim()) continue;
        try {
            const cmd = JSON.parse(line);
            const act = cmd.action;
            let res;
            if (act === "start_sampling") {
                await primary.host._sampling.start(undefined, 5, "graph", false);
                res = primary.snapshotState();
            } else if (act === "stop_sampling") {
                await primary.host._sampling.stop();
                res = primary.snapshotState();
            } else if (act === "emit_sample") {
                const latMs = primary.emitSamples(cmd.samples, cmd.t);
                res = { ...primary.snapshotState(), delivery_latency_ms: latMs };
            } else if (act === "run_burst") {
                res = await primary.runBurst(cmd);
            } else if (act === "call_tool") {
                const isB = cmd.target === "project_b";
                res = await invokeMcpTool(
                    cmd.tool,
                    cmd.args || {},
                    isB ? workspaceB : workspaceA,
                    isB ? INSTANCE_B : INSTANCE_A
                );
            } else if (act === "close_panel") {
                await primary.closePanel();
                res = primary.snapshotState();
            } else if (act === "reopen_panel") {
                await primary.reopenPanel();
                res = primary.snapshotState();
            } else if (act === "sample_gap") {
                primary.host._sampling.handleSampleGap({ reason: cmd.reason || "backlog_dropped" });
                res = primary.snapshotState();
            } else if (act === "change_elf") {
                primary.changeElf(cmd.sha256);
                res = primary.snapshotState();
            } else if (act === "switch_session") {
                primary.switchSession(cmd.reason);
                res = primary.snapshotState();
            } else if (act === "simulate_transport_disconnect") {
                await primary.host._agentService.stop();
                res = { ...primary.snapshotState(), bridge_stopped: true };
            } else if (act === "simulate_transport_reconnect") {
                const newDesc = await primary.host._agentService.start();
                writeRegistryAndPointer(INSTANCE_A, workspaceA, newDesc);
                primary.switchSession(cmd.reason || "transport_reconnected");
                res = {
                    ...primary.snapshotState(),
                    bridge_stopped: false,
                    port_a: newDesc.port
                };
            } else if (act === "set_max_batches") {
                primary.host._labStreamService.maxBatchesPerSubscription = Number(cmd.max_batches);
                res = { max_batches: primary.host._labStreamService.maxBatchesPerSubscription };
            } else if (act === "state") {
                res = primary.snapshotState();
            } else if (act === "shutdown") {
                primary.host._labStreamService.dispose();
                primary.host._sampling.dispose();
                await primary.samplingArchive.dispose();
                await primary.host._agentService.stop();
                await secondary.host._agentService.stop();
                process.stdout.write(`${JSON.stringify({ ok: true, result: { stopped: true } })}\n`);
                break;
            } else {
                throw new Error(`Unknown action: ${act}`);
            }
            process.stdout.write(`${JSON.stringify({ ok: true, result: res })}\n`);
        } catch (error) {
            process.stdout.write(`${JSON.stringify({ ok: false, error: error.message })}\n`);
        }
    }
    process.exit(0);
})().catch((error) => {
    process.stderr.write(`${error.stack || error.message}\n`);
    process.exit(1);
});
