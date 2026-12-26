"use strict";

/**
 * 面向 T11 联调验证的上游开发副本回环宿主。
 * 直接加载开发副本中的真实 AgentBridge、AgentService、agentRoutes、LiveWatchController、
 * batchedFrameDelivery、samplingSessionLauncher、ChartHistoryFeed 与 LabStreamService，
 * 仅使用内存 ELF 符号与无硬件测试帧验证真实授权路由与采样管线。
 */
const fs = require("fs");
const path = require("path");
const readline = require("readline");

const devDir = process.argv[2];
const registryDir = process.argv[3] || "";
const workspaceDir = process.argv[4] || "/tmp/emberlab-t11-workspace";
if (!devDir) {
    process.stderr.write("Usage: node upstream_t11_harness.cjs <devDir> [registryDir] [workspaceDir]\n");
    process.exit(2);
}

const requireFromDev = (relPath) => require(path.join(devDir, relPath));
const { AgentBridge } = requireFromDev("src/agentBridge");
const { AgentService } = requireFromDev("src/services/agentService");
const { createAgentRoutes } = requireFromDev("src/services/agentRoutes");
const { LiveWatchController } = requireFromDev("src/services/liveWatchController");
const { LiveWatchService } = requireFromDev("src/services/liveWatchService");
const { SamplingCoordinator } = requireFromDev("src/services/samplingCoordinator");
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
        elf: { path: "/tmp/motor_bench.elf", sha256: "11111111111111111111111111111111" },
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
    let trusted = true;

    const createPanel = () => ({
        panelId: 1,
        watchKey: CACHE_KEYS.watchList,
        ready: true,
        disposed: false,
        latestSamples: new Map(),
        historyRevision: 0,
        post: () => {}
    });
    let panelEntry = createPanel();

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
            status: () => ({ mode: "stopped", canRead: false })
        },
        debugLaunch: { managedServer: null, starting: false, commandPending: false, liveSession: () => null },
        _livePanels: new Map([[1, panelEntry]]),
        _samplingArchive: {
            limitReached: false,
            failed: false,
            rows: 0,
            indexedBytes: 0,
            generations: new Map(),
            status: () => ({ rows: 0, variables: [] }),
            clear: () => {},
            append: () => {},
            appendFrames: () => {}
        },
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
        _agentOps: {
            readRunning: false,
            _samplingStatus: null,
            clearHistory: async ({ panelId }) => {
                const target = host._livePanels.get(panelId);
                return { panelId, historyRevision: await host._historyFeed.clear(target) };
            }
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
    host._sampling = new LiveWatchController(host, {
        vscode: { workspace: { getConfiguration: () => ({ get: (_k, d) => d }) } },
        frequencyHz: 200
    });
    host._labStreamService = new LabStreamService(host, {
        maxSubscriptions: 3,
        maxBatchesPerSubscription: 3,
        defaultTimeoutMs: 120
    });
    const routes = createAgentRoutes(host);
    host._agentService = new AgentService({
        Bridge: AgentBridge,
        isTrusted: () => trusted,
        workspaceProvider: () => workspaceDir,
        workspaceFoldersProvider: () => [workspaceDir],
        onAudit: (entry) => auditLog.push(entry),
        handlers: routes
    });

    let failNextPlanRefresh = false;
    const origRefresh = host._sampling.refreshSamplingPlan.bind(host._sampling);
    host._sampling.refreshSamplingPlan = async (...args) => {
        if (failNextPlanRefresh) {
            failNextPlanRefresh = false;
            throw Object.assign(new Error("plan rejected"), { code: "PLAN_REJECTED" });
        }
        return origRefresh(...args);
    };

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

    const snapshotState = () => {
        const session = sessions.at(-1);
        return {
            panel_count: host._livePanels.size,
            chart_watch_names: watchLists.get(CACHE_KEYS.watchList).map((item) => item.name),
            curve_visibility: curveVisibility.get(CACHE_KEYS.watchList),
            panel_latest_names: [...panelEntry.latestSamples.keys()],
            sampling_running: host._sampling.running,
            session_stopped: session ? session.stopped : null,
            planned_graph_names: session?.lastPlan?.graphItems?.map((item) => item.name) || [],
            active_read_plan_names: host._sampling.activeReadPlan().map((item) => item.name),
            active_subscription_count: host._labStreamService.subscriptions.size,
            lab_watch_names: host._labStreamService.watchItems().map((item) => item.name),
            backpressured: host._samplingCoordinator.backpressured,
            audit_log: auditLog
        };
    };

    return {
        host,
        sessions,
        emitSamples,
        emitFrames,
        snapshotState,
        setTrusted: (val) => {
            trusted = Boolean(val);
        },
        failNextRefresh: () => {
            failNextPlanRefresh = true;
        },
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
        }
    };
}

function writeTempRegistry(descriptor) {
    if (!registryDir) return "";
    fs.mkdirSync(registryDir, { recursive: true });
    const instanceId = "48c61bce000000000000000000000011";
    const filePath = path.join(registryDir, `${instanceId}.json`);
    const record = {
        ...descriptor,
        instanceId,
        hostApp: "T11-Headless-Harness",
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
        await state.host._sampling.start(undefined, 5, "graph", false);
        return state.snapshotState();
    }
    if (action === "stop_sampling") {
        await state.host._sampling.stop();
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
    if (action === "emit_sample_delayed") {
        setTimeout(() => state.emitSamples(cmd.samples, cmd.t), cmd.delay_ms || 30);
        return { scheduled: true };
    }
    if (action === "close_panel") {
        await state.closePanel();
        return state.snapshotState();
    }
    if (action === "reopen_panel") {
        await state.reopenPanel();
        return state.snapshotState();
    }
    if (action === "set_trusted") {
        state.setTrusted(cmd.trusted);
        return { trusted: Boolean(cmd.trusted) };
    }
    if (action === "sample_gap") {
        state.host._sampling.handleSampleGap({ reason: cmd.reason || "backlog_dropped" });
        return { ok: true };
    }
    if (action === "change_elf") {
        state.changeElf(cmd.sha256);
        return { ok: true };
    }
    if (action === "fail_next_refresh") {
        state.failNextRefresh();
        return { armed: true };
    }
    if (action === "state") {
        return state.snapshotState();
    }
    if (action === "shutdown") {
        state.host._labStreamService.dispose();
        state.host._sampling.dispose();
        await state.host._agentService.stop();
        return { stopped: true };
    }
    throw new Error(`Unknown command action: ${action}`);
}

(async () => {
    const state = createHarnessState();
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
