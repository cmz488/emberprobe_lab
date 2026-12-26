"use strict";

/**
 * 面向 v0.1 T19 联调验证的上游开发副本回环宿主。
 * 直接加载开发副本中的真实 AgentBridge、AgentService、createAgentRoutes、LabComputeService、
 * src/agent/client.js（callVia / diagnosticForError）、src/mcp/tools.js 与 src/mcp/results.js，
 * 在隔离测试目录启动多工程 Bridge 与未安装 Lab 对照 Bridge，全程不触碰真实硬件与凭据。
 */
const fs = require("fs");
const path = require("path");
const readline = require("readline");

const devDir = process.argv[2];
const registryDir = process.argv[3];
const workspaceA = process.argv[4];
const workspaceB = process.argv[5];
const workspaceUninit = process.argv[6];
const labCommand = process.argv[7];
const labBaseArgsJson = process.argv[8] || '["mcp-dispatch"]';

if (!devDir || !registryDir || !workspaceA || !workspaceB || !workspaceUninit || !labCommand) {
    process.stderr.write(
        "Usage: node upstream_t19_harness.cjs <devDir> <registryDir> <wsA> <wsB> <wsUninit> <labCmd> [labBaseArgsJson]\n"
    );
    process.exit(2);
}

const labBaseArgs = JSON.parse(labBaseArgsJson);
const requireFromDev = (relPath) => require(path.join(devDir, relPath));
const { AgentBridge } = requireFromDev("src/agentBridge");
const { AgentService } = requireFromDev("src/services/agentService");
const { createAgentRoutes } = requireFromDev("src/services/agentRoutes");
const { LabComputeService } = requireFromDev("src/services/labComputeService");
const { callVia } = requireFromDev("src/agent/client");
const tools = requireFromDev("src/mcp/tools");
const results = requireFromDev("src/mcp/results");
const { versionLabel } = requireFromDev("src/buildInfo");
const pkgJson = JSON.parse(fs.readFileSync(path.join(devDir, "package.json"), "utf8"));

const toolByName = new Map(tools.TOOLS.map((tool) => [tool.name, tool]));

function createProjectBridge(label, workspaceDir, instanceId, labOptions) {
    const auditLog = [];
    let trusted = true;
    const host = {
        _commandContext: () => ({ cwd: workspaceDir }),
        _configurationSnapshot: async () => ({
            backend: "openocd",
            elf: `/tmp/${label}.elf`,
            interface: "cmsis-dap.cfg",
            target: "stm32f4x.cfg",
            workspace: workspaceDir
        }),
        _agentOps: {
            listVariables: async () => ({
                items: [{ name: `${label}_temp`, type: "f32", address: "0x20000000" }],
                total: 1
            }),
            controlSampling: async () => ({ running: false, frequencyHz: 100 })
        }
    };
    host._labComputeService = new LabComputeService(host, {
        workspaceProvider: () => workspaceDir,
        ...labOptions
    });
    const routes = createAgentRoutes(host, () => []);
    const agentService = new AgentService({
        Bridge: AgentBridge,
        isTrusted: () => trusted,
        workspaceProvider: () => workspaceDir,
        workspaceFoldersProvider: () => [workspaceDir],
        onAudit: (entry) => auditLog.push(entry),
        handlers: routes
    });
    host._agentService = agentService;

    return {
        label,
        workspaceDir,
        instanceId,
        agentService,
        auditLog,
        descriptor: null,
        setTrusted(val) {
            trusted = Boolean(val);
        }
    };
}

function writeRegistryRecord(instanceId, workspaceDir, descriptor) {
    fs.mkdirSync(registryDir, { recursive: true });
    const filePath = path.join(registryDir, `${instanceId}.json`);
    const record = {
        ...descriptor,
        instanceId,
        hostApp: "T19-Headless-Harness",
        extensionVersion: pkgJson.version,
        primaryWorkspace: workspaceDir,
        workspaceFolders: [workspaceDir]
    };
    fs.writeFileSync(filePath, JSON.stringify(record, null, 2), { mode: 0o600 });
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
        client: "emberlab-t19-verifier/0.1.0",
        instance: instanceId || undefined,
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

async function handleCommand(bridges, cmd) {
    if (cmd.action === "list_tools") {
        const labTools = tools.TOOLS.filter((item) => item.toolset === "lab").map(tools.listing);
        return {
            toolsets: [...tools.TOOLSETS],
            total_tools: tools.TOOLS.length,
            lab_tools: labTools
        };
    }
    if (cmd.action === "call_tool") {
        return invokeMcpTool(cmd.tool, cmd.args || {}, cmd.workspace, cmd.instance_id);
    }
    if (cmd.action === "set_trusted") {
        const target = bridges[cmd.target];
        if (!target) throw new Error(`Unknown target bridge: ${cmd.target}`);
        target.setTrusted(cmd.trusted);
        return { target: cmd.target, trusted: Boolean(cmd.trusted) };
    }
    if (cmd.action === "audit_log") {
        const target = bridges[cmd.target];
        if (!target) throw new Error(`Unknown target bridge: ${cmd.target}`);
        return { target: cmd.target, audit_log: target.auditLog };
    }
    if (cmd.action === "shutdown") {
        for (const entry of Object.values(bridges)) {
            await entry.agentService.stop();
        }
        return { stopped: true };
    }
    throw new Error(`Unknown action: ${cmd.action}`);
}

(async () => {
    const missingBin = path.join(registryDir, "missing-emberlab-not-installed");
    const bridges = {
        project_a: createProjectBridge("project_a", workspaceA, "48c61bce000000000000000000000a19", {
            command: labCommand,
            baseArgs: labBaseArgs
        }),
        project_b: createProjectBridge("project_b", workspaceB, "48c61bce000000000000000000000b19", {
            command: labCommand,
            baseArgs: labBaseArgs
        }),
        uninitialized: createProjectBridge("uninitialized", workspaceUninit, "48c61bce000000000000000000000c19", {
            command: labCommand,
            baseArgs: labBaseArgs
        }),
        no_lab: createProjectBridge("no_lab", workspaceA, "48c61bce000000000000000000000d19", {
            command: missingBin,
            baseArgs: ["mcp-dispatch"]
        })
    };

    const bridgeInfo = {};
    for (const [key, entry] of Object.entries(bridges)) {
        const desc = await entry.agentService.start();
        entry.descriptor = desc;
        writeRegistryRecord(entry.instanceId, entry.workspaceDir, desc);
        bridgeInfo[key] = {
            instance_id: entry.instanceId,
            host: desc.host,
            port: desc.port,
            token: desc.token,
            workspace: entry.workspaceDir
        };
    }

    const ready = {
        ready: true,
        package_version: pkgJson.version,
        build_version_label: versionLabel(pkgJson.version, path.join(devDir, "src")),
        bridges: bridgeInfo
    };
    process.stdout.write(`${JSON.stringify(ready)}\n`);

    const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
    for await (const line of rl) {
        if (!line.trim()) continue;
        try {
            const cmd = JSON.parse(line);
            const result = await handleCommand(bridges, cmd);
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
