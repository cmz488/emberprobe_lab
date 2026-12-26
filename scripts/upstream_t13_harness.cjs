"use strict";

/**
 * 面向 T13 原始样本核对的上游开发副本无硬件回环宿主。
 * 直接加载开发副本中的真实 AgentBridge、AgentService、agentRoutes、AgentOperations、
 * SamplingArchive、LiveWatchController、LiveWatchService、ChartHistoryFeed 与 LabStreamService，
 * 仅使用内存 ELF 符号与无硬件合成帧验证真实授权路由、公开 CSV 归档导出与 Lab 独立增量拉取。
 * 绝不调用探针、配置硬件或修改外部开发副本。
 */
const fs = require("fs");
const os = require("os");
const path = require("path");
const readline = require("readline");

const devDir = process.argv[2];
const registryDir = process.argv[3] || "";
const workspaceDir = process.argv[4] || path.join(os.tmpdir(), "emberlab-t13-workspace");
const archiveDir = process.argv[5] || fs.mkdtempSync(path.join(os.tmpdir(), "emberlab-t13-archive-"));

if (!devDir) {
    process.stderr.write(
        "Usage: node upstream_t13_harness.cjs <devDir> [registryDir] [workspaceDir] [archiveDir]\n"
    );
    process.exit(2);
}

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
const { ProbeCoordinator } = requireFromDev("src/probeCoordinator");
const { CACHE_KEYS } = requireFromDev("src/cacheKeys");
const elfSymbols = requireFromDev("src/elfSymbols");
const { versionLabel } = requireFromDev("src/buildInfo");
const pkgJson = JSON.parse(fs.readFileSync(path.join(devDir, "package.json"), "utf8"));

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

function createHarnessState() {
    const elfData = {
        elf: { path: "/tmp/t13_bench_synthetic.elf", sha256: "33333333333333333333333333333333" },
        memory: { sections: [{ name: ".bss", addr: 0x20000000, size: 0x1000, flags: 3, type: 8 }] },
        symbols: [
            { name: "motor_speed", address: 0x20000000, size: 4, watchType: "f32" },
            { name: "motor_current", address: 0x20000004, size: 4, watchType: "f32" },
            { name: "hidden_curve_var", address: 0x20000008, size: 4, watchType: "u32" },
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

    const panelEntry = {
        panelId: 1,
        watchKey: CACHE_KEYS.watchList,
        ready: true,
        disposed: false,
        panel: { title: "Live Watch #1", visible: true },
        latestSamples: new Map(),
        historyRevision: 0,
        post: () => {}
    };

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
            agentStatus: () => ({ state: "stopped" })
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
            target: "stm32f4x.cfg"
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
        maxSubscriptions: 4,
        maxBatchesPerSubscription: 64,
        defaultTimeoutMs: 120
    });
    host._agentOps = new AgentOperations(host, { vscode: mockVscode, ManagedOpenOcdSession: null });

    const routes = createAgentRoutes(host);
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
        session.handlers.onSample(raw, t);
    };

    const emitFrames = (frames) => {
        const session = sessions.at(-1);
        const rawFrames = frames.map((frame) => ({
            t: frame.t,
            samples: frame.samples.map((item) => ({
                name: item.name,
                bytes: encodeScalarBytes(typeByName.get(item.name), item.value)
            }))
        }));
        session.handlers.onSampleFrames(rawFrames);
    };

    const snapshotLayout = () => ({
        panel_ids: [...host._livePanels.keys()],
        focused_panel_id: host._focusedLivePanel()?.panelId ?? null,
        chart_watch_names: watchLists.get(CACHE_KEYS.watchList).map((item) => item.name),
        sidebar_watch_names: watchLists.get(CACHE_KEYS.sidebarWatchList).map((item) => item.name),
        curve_visibility: { ...(curveVisibility.get(CACHE_KEYS.watchList) || {}) }
    });

    const snapshotState = () => {
        const session = sessions.at(-1);
        const archiveStatus = samplingArchive.status(CACHE_KEYS.watchList);
        return {
            layout: snapshotLayout(),
            sampling_running: host._sampling.running,
            planned_graph_names: session?.lastPlan?.graphItems?.map((item) => item.name) || [],
            active_subscription_count: host._labStreamService.subscriptions.size,
            archive_rows: archiveStatus.rows,
            archive_variables: archiveStatus.variables,
            audit_log_count: auditLog.length
        };
    };

    return { host, samplingArchive, emitSamples, emitFrames, snapshotLayout, snapshotState };
}

function writeTempRegistry(descriptor) {
    if (!registryDir) return "";
    fs.mkdirSync(registryDir, { recursive: true });
    const instanceId = "48c61bce000000000000000000000013";
    const filePath = path.join(registryDir, `${instanceId}.json`);
    const record = {
        ...descriptor,
        instanceId,
        hostApp: "T13-Headless-Loopback",
        extensionVersion: pkgJson.version,
        primaryWorkspace: workspaceDir,
        workspaceFolders: [workspaceDir]
    };
    fs.writeFileSync(filePath, JSON.stringify(record, null, 2), { mode: 0o600 });
    return instanceId;
}

async function handleCommand(state, cmd) {
    const action = cmd.action;
    if (action === "start_sampling") {
        await state.samplingArchive.ready;
        await state.host._sampling.start(undefined, 5, "graph", false);
        return state.snapshotState();
    }
    if (action === "emit_sample") {
        state.emitSamples(cmd.samples, cmd.t);
        return state.snapshotState();
    }
    if (action === "emit_frames") {
        state.emitFrames(cmd.frames);
        return state.snapshotState();
    }
    if (action === "sample_gap") {
        state.host._sampling.handleSampleGap({ reason: cmd.reason || "backlog_dropped" });
        return { ok: true };
    }
    if (action === "flush_archive") {
        await state.samplingArchive.flush();
        return state.snapshotState();
    }
    if (action === "layout_snapshot") {
        return state.snapshotLayout();
    }
    if (action === "state") {
        return state.snapshotState();
    }
    if (action === "shutdown") {
        state.host._labStreamService.dispose();
        state.host._sampling.dispose();
        await state.samplingArchive.dispose();
        await state.host._agentService.stop();
        return { stopped: true };
    }
    throw new Error(`Unknown command action: ${action}`);
}

(async () => {
    const state = createHarnessState();
    await state.samplingArchive.ready;
    const descriptor = await state.host._agentService.start();
    const instanceId = writeTempRegistry(descriptor);
    const ready = {
        ready: true,
        host: descriptor.host,
        port: descriptor.port,
        token: descriptor.token,
        instance_id: instanceId,
        package_version: pkgJson.version,
        build_version_label: versionLabel(pkgJson.version, path.join(devDir, "src"))
    };
    process.stdout.write(`${JSON.stringify(ready)}\n`);

    const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
    for await (const line of rl) {
        if (!line.trim()) continue;
        try {
            const cmd = JSON.parse(line);
            const result = await handleCommand(state, cmd);
            process.stdout.write(`${JSON.stringify({ ok: true, result })}\n`);
            if (cmd.action === "shutdown") break;
        } catch (error) {
            process.stdout.write(`${JSON.stringify({ ok: false, error: error.message })}\n`);
        }
    }
    process.exit(0);
})().catch((error) => {
    process.stderr.write(`${error.stack || error.message}\n`);
    process.exit(1);
});
