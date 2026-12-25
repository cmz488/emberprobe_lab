"use strict";

// 跨语言 Bridge 契约样例的 Node.js CommonJS 消费者与校验器（供上游 EmberProbe 复用）
const assert = require("assert");
const crypto = require("crypto");
const fs = require("fs");
const path = require("path");

const SCHEMA_VERSION = 1;
const UPSTREAM_BASELINE_COMMIT = "48c61bceabec9080f1e44303199e3cc0ba06beb1";
const METHOD_NAME_RE = /^[a-z][a-zA-Z0-9.]*$/;
const PROPOSED_REALTIME_METHODS = Object.freeze([
    "lab.subscribe",
    "lab.pull",
    "lab.history.query",
    "lab.unsubscribe"
]);
const LEGACY_SNAPSHOT_METHODS = Object.freeze(["variables.exportCsv", "variables.sample"]);
const CLOCK_SOURCE_ROLES = Object.freeze({
    device_monotonic: "device_sampling",
    probe_monotonic: "probe_read",
    host_monotonic_aligned: "host_received",
    host_wall: "host_received"
});
const CLOCK_SOURCE_ALLOWED_UNITS = Object.freeze({
    device_monotonic: new Set(["s", "ms", "us"]),
    probe_monotonic: new Set(["s", "ms", "us"]),
    host_monotonic_aligned: new Set(["ms", "s"]),
    host_wall: new Set(["ms", "s"])
});
const FLOAT_VALUE_TYPES = new Set(["float", "float32", "float64", "f32", "f64"]);
const INTEGER_VALUE_TYPES = new Set([
    "int", "int8", "int16", "int32", "int64",
    "uint8", "uint16", "uint32", "uint64",
    "i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64"
]);
const BOOL_VALUE_TYPES = new Set(["bool"]);

function readJsonFile(filePath) {
    return JSON.parse(fs.readFileSync(filePath, "utf8"));
}

function loadContractBundle(baseDir = __dirname) {
    return {
        baseDir,
        manifest: readJsonFile(path.join(baseDir, "manifest.json")),
        subscriptionAndPull: readJsonFile(path.join(baseDir, "subscription_and_pull.json")),
        retransmitAndSameTimestamp: readJsonFile(path.join(baseDir, "retransmit_and_same_timestamp.json")),
        errorsAndLegacy: readJsonFile(path.join(baseDir, "errors_and_legacy.json")),
        negativeContractCases: readJsonFile(path.join(baseDir, "negative_contract_cases.json"))
    };
}

function checkClockContract(clockSource, timeSourceRole, timeUnit) {
    const expectedRole = CLOCK_SOURCE_ROLES[clockSource];
    if (!expectedRole || timeSourceRole !== expectedRole) return false;
    const allowedUnits = CLOCK_SOURCE_ALLOWED_UNITS[clockSource];
    return timeUnit === undefined || timeUnit === null || allowedUnits.has(timeUnit);
}

function assertClockContract(clockSource, timeSourceRole, timeUnit, contextLabel) {
    assert.ok(
        checkClockContract(clockSource, timeSourceRole, timeUnit),
        `${contextLabel}: 非法时钟/角色/单位组合 ${clockSource}/${timeSourceRole}/${timeUnit}`
    );
}

function isValidSampleValueForChannel(value, valueType) {
    if (value === null) return true;
    if (BOOL_VALUE_TYPES.has(valueType)) return typeof value === "boolean";
    if (FLOAT_VALUE_TYPES.has(valueType)) return typeof value === "number" && Number.isFinite(value);
    if (INTEGER_VALUE_TYPES.has(valueType)) {
        return typeof value === "number" && Number.isSafeInteger(value);
    }
    return typeof value === "boolean" || (typeof value === "number" && Number.isFinite(value));
}

function canonicalDigestValue(value, valueType) {
    if (value === null) return ["null", "null"];
    if (typeof value === "boolean") return ["bool", value ? "true" : "false"];
    if (FLOAT_VALUE_TYPES.has(valueType) && typeof value === "number" && Number.isFinite(value)) {
        const normalized = Object.is(value, -0) ? 0 : value;
        return ["float", String(normalized)];
    }
    if (INTEGER_VALUE_TYPES.has(valueType) && typeof value === "number" && Number.isSafeInteger(value)) {
        const normalized = Object.is(value, -0) ? 0 : value;
        return ["int", String(normalized)];
    }
    return [typeof value, String(value)];
}

function batchPayloadSignature(batch, channelMap = null) {
    const hasher = crypto.createHash("sha256");
    const header = JSON.stringify([
        batch.session_id,
        batch.subscription_id ?? null,
        batch.batch_seq,
        Boolean(batch.discontinuous),
        batch.boundary_reason ?? null,
        batch.clock_source ?? null,
        batch.time_unit ?? null,
        batch.samples.length
    ]);
    hasher.update(header, "utf8");
    for (const sample of batch.samples) {
        const ch = channelMap ? channelMap.get(sample.channel_id) : null;
        const [typeTag, normVal] = canonicalDigestValue(sample.value, ch ? ch.value_type : null);
        const ts = Object.is(sample.timestamp, -0) ? 0 : sample.timestamp;
        const probeTs = sample.probe_read_at == null ? null : (Object.is(sample.probe_read_at, -0) ? 0 : sample.probe_read_at);
        const row = JSON.stringify([
            sample.channel_id,
            ts,
            typeTag,
            normVal,
            Boolean(sample.valid),
            Boolean(sample.missing),
            probeTs
        ]);
        hasher.update("\n", "utf8");
        hasher.update(row, "utf8");
    }
    return hasher.digest("hex");
}

function invalidCapability(errorCode = "INVALID_CAPABILITIES_RESPONSE") {
    return {
        realtime_supported: false,
        outcome_kind: "invalid_response",
        error_code: errorCode,
        missing_realtime_methods: [...PROPOSED_REALTIME_METHODS],
        legacy_snapshot_methods: [],
        can_masquerade_via_csv: false,
        offline_recording_allowed: true
    };
}

function isPlainObject(value) {
    return value !== null && typeof value === "object" && !Array.isArray(value);
}

function optionalStrField(obj, key) {
    const val = obj[key];
    if (val === undefined || val === null) return { ok: true, value: null };
    if (typeof val !== "string") return { ok: false, value: null };
    const trimmed = val.trim();
    return { ok: true, value: trimmed ? trimmed : null };
}

function optionalNonNegIntField(obj, key) {
    const val = obj[key];
    if (val === undefined || val === null) return { ok: true, value: null };
    if (typeof val !== "number" || !Number.isSafeInteger(val) || val < 0) {
        return { ok: false, value: null };
    }
    return { ok: true, value: val };
}

function optionalFiniteNumberField(obj, key) {
    const val = obj[key];
    if (val === undefined || val === null) return { ok: true, value: null };
    if (typeof val !== "number" || !Number.isFinite(val)) return { ok: false, value: null };
    return { ok: true, value: val };
}

function classifyCapabilities(envelope) {
    if (!isPlainObject(envelope)) {
        return invalidCapability();
    }
    if (envelope.ok !== true) {
        const err = isPlainObject(envelope.error) ? envelope.error : null;
        const rawCode = err ? err.code : null;
        const code = typeof rawCode === "string" && rawCode.trim() ? rawCode.trim() : "INVALID_RESPONSE";
        const isMissing = code === "METHOD_NOT_FOUND";
        return {
            realtime_supported: false,
            outcome_kind: isMissing ? "capability_missing" : "invalid_response",
            error_code: code,
            missing_realtime_methods: [...PROPOSED_REALTIME_METHODS],
            legacy_snapshot_methods: [],
            can_masquerade_via_csv: false,
            offline_recording_allowed: true
        };
    }
    const result = envelope.result;
    if (!isPlainObject(result)) {
        return invalidCapability("INVALID_RESPONSE");
    }
    if (result.protocol !== undefined && result.protocol !== null && !Number.isInteger(result.protocol)) {
        return invalidCapability("INVALID_CAPABILITIES_RESPONSE");
    }
    if (!Array.isArray(result.methods) || result.methods.some((m) => typeof m !== "string" || !m.trim())) {
        return invalidCapability("INVALID_CAPABILITIES_RESPONSE");
    }
    const methodSet = new Set(result.methods.map((m) => m.trim()));
    const missing = PROPOSED_REALTIME_METHODS.filter((name) => !methodSet.has(name));
    const legacySnapshots = LEGACY_SNAPSHOT_METHODS.filter((name) => methodSet.has(name));
    const supported = missing.length === 0;
    return {
        realtime_supported: supported,
        outcome_kind: supported ? "supported" : "capability_missing",
        error_code: null,
        missing_realtime_methods: missing,
        legacy_snapshot_methods: legacySnapshots,
        can_masquerade_via_csv: false,
        offline_recording_allowed: true
    };
}

const ERROR_CODE_RULES = Object.freeze({
    BRIDGE_TIMEOUT: ["timeout", true, false, false, null],
    CURSOR_EXPIRED: ["cursor_expired", false, true, false, "cursor_expired"],
    HISTORY_CLEARED: ["history_cleared", false, true, true, "history_cleared"],
    SESSION_CHANGED: ["session_changed", false, true, true, "session_changed"],
    METHOD_NOT_FOUND: ["capability_missing", false, false, false, null],
    SUBSCRIPTION_NOT_FOUND: ["subscription_not_found", false, true, false, null],
    SUBSCRIPTION_CAPACITY_EXCEEDED: ["capacity_exceeded", false, false, false, null]
});

function invalidErrorOutcome(errorCode = "INVALID_ERROR_ENVELOPE") {
    return {
        ok: false,
        outcome_kind: "invalid_response",
        error_code: errorCode,
        missing_sample_count: null,
        retry_same_cursor_safe: false,
        requires_resubscribe: false,
        requires_user_reconfirm: false,
        boundary_kind: null,
        can_masquerade_via_csv: false,
        offline_recording_allowed: true
    };
}

const ERROR_STR_FIELDS = Object.freeze([
    "session_id",
    "subscription_id",
    "requested_cursor",
    "cursor",
    "reason",
    "method",
    "clock_source",
    "time_unit",
    "time_source_role"
]);

function validateErrorDetailsFields(details) {
    for (const field of ERROR_STR_FIELDS) {
        if (!optionalStrField(details, field).ok) {
            return { errorCode: "INVALID_ERROR_ENVELOPE", missingCount: null };
        }
    }
    const clockSource = optionalStrField(details, "clock_source").value;
    const timeUnit = optionalStrField(details, "time_unit").value;
    const timeRole = optionalStrField(details, "time_source_role").value;
    if (clockSource !== null && !checkClockContract(clockSource, timeRole, timeUnit)) {
        return { errorCode: "CLOCK_CONTRACT_MISMATCH", missingCount: null };
    }
    const currRev = optionalNonNegIntField(details, "current_history_revision");
    const histRev = optionalNonNegIntField(details, "history_revision");
    const missing = optionalNonNegIntField(details, "missing_sample_count");
    const clearedMs = optionalFiniteNumberField(details, "cleared_at_host_ms");
    if (!currRev.ok || !histRev.ok || !missing.ok || !clearedMs.ok) {
        return { errorCode: "INVALID_ERROR_ENVELOPE", missingCount: null };
    }
    return { errorCode: null, missingCount: missing.value };
}

function classifyBridgeError(envelope) {
    if (!isPlainObject(envelope) || !isPlainObject(envelope.error)) {
        return invalidErrorOutcome("INVALID_ERROR_ENVELOPE");
    }
    const err = envelope.error;
    const codeField = optionalStrField(err, "code");
    const msgField = optionalStrField(err, "message");
    if (!codeField.ok || !msgField.ok) {
        return invalidErrorOutcome("INVALID_ERROR_ENVELOPE");
    }
    const code = codeField.value || "UNKNOWN_ERROR";
    const rule = ERROR_CODE_RULES[code];
    if (!rule) {
        return invalidErrorOutcome(code);
    }
    if (err.details !== undefined && err.details !== null && !isPlainObject(err.details)) {
        return invalidErrorOutcome("INVALID_ERROR_ENVELOPE");
    }
    const details = isPlainObject(err.details) ? err.details : {};
    const checked = validateErrorDetailsFields(details);
    if (checked.errorCode) {
        return invalidErrorOutcome(checked.errorCode);
    }
    const [outcomeKind, retrySafe, needResub, needReconfirm, boundaryKind] = rule;
    return {
        ok: false,
        outcome_kind: outcomeKind,
        error_code: code,
        missing_sample_count: outcomeKind === "timeout" ? null : checked.missingCount,
        retry_same_cursor_safe: retrySafe,
        requires_resubscribe: needResub,
        requires_user_reconfirm: needReconfirm,
        boundary_kind: boundaryKind,
        can_masquerade_via_csv: false,
        offline_recording_allowed: true
    };
}

class BridgeContinuationVerifier {
    constructor(subscribeResult) {
        if (subscribeResult.independent_of_chart_ui !== true) {
            throw Object.assign(new Error("独立订阅必须声明 independent_of_chart_ui=true"), {
                code: "CHART_DEPENDENT_SUBSCRIPTION_REJECTED"
            });
        }
        this.subscriptionId = subscribeResult.subscription_id;
        this.sessionId = subscribeResult.session.session_id;
        this.clockSource = subscribeResult.session.clock_source;
        this.timeSourceRole = subscribeResult.session.time_source_role;
        this.timeUnit = subscribeResult.session.time_unit;
        assertClockContract(this.clockSource, this.timeSourceRole, this.timeUnit, "subscribe.session");
        this.channels = new Map(subscribeResult.channels.map((ch) => [ch.channel_id, ch]));
        this.currentCursor = subscribeResult.initial_cursor;
        this.cursorRanks = new Map([[subscribeResult.initial_cursor, 0]]);
        this.batchCursors = new Map();
        this.highestAcceptedSeq = null;
        this.historyRevision = subscribeResult.history_revision;
        this.state = "active";
        this.boundaries = [];
        this.seenDigests = new Map();
        this.acceptedBatchSeqs = [];
        this.retransmittedBatchSeqs = [];
        this.acceptedSamples = [];
    }

    _reject(errorCode, outcomeKind = "invalid_response") {
        return {
            ok: false,
            outcome_kind: outcomeKind,
            error_code: errorCode,
            current_cursor: this.currentCursor,
            can_masquerade_via_csv: false
        };
    }

    _applyError(envelope) {
        const outcome = classifyBridgeError(envelope);
        if (outcome.outcome_kind === "invalid_response") {
            return outcome;
        }
        const details = envelope?.error?.details;
        if (details && typeof details === "object") {
            if (details.subscription_id !== undefined && details.subscription_id !== null && details.subscription_id !== this.subscriptionId) {
                return this._reject("SUBSCRIPTION_MISMATCH");
            }
            if (details.session_id !== undefined && details.session_id !== null && details.session_id !== this.sessionId) {
                return this._reject("SESSION_IDENTITY_MISMATCH");
            }
        }
        if (outcome.boundary_kind) {
            this.boundaries.push({ kind: outcome.boundary_kind });
        }
        if (outcome.requires_user_reconfirm) this.state = "reconfirm_required";
        else if (outcome.requires_resubscribe) this.state = "resubscribe_required";
        return outcome;
    }

    _checkPollInvariants(res) {
        if (!res || typeof res !== "object" || !Array.isArray(res.batches)) {
            return this._reject("INVALID_PULL_RESPONSE");
        }
        if (typeof res.atomic_sync_guaranteed !== "boolean") {
            return this._reject("INVALID_PULL_RESPONSE");
        }
        if (res.atomic_sync_guaranteed === true) {
            return this._reject("UNSUPPORTED_ATOMIC_SYNC_CLAIM");
        }
        if (!["batches", "timeout", "session_ended"].includes(res.poll_status)) {
            return this._reject("INVALID_PULL_RESPONSE");
        }
        if (typeof res.timed_out !== "boolean" || typeof res.has_more !== "boolean") {
            return this._reject("INVALID_PULL_RESPONSE");
        }
        if ((res.poll_status === "timeout") !== res.timed_out) {
            return this._reject("INVALID_PULL_RESPONSE");
        }
        if (
            res.poll_status === "timeout" &&
            (res.batches.length > 0 || res.next_cursor !== res.cursor || res.has_more || (res.missing_sample_count ?? null) !== null)
        ) {
            return this._reject("INVALID_PULL_RESPONSE");
        }
        if (res.poll_status === "session_ended" && res.has_more) {
            return this._reject("INVALID_PULL_RESPONSE");
        }
        if (res.poll_status === "session_ended" && res.batches.length === 0 && res.next_cursor !== res.cursor) {
            return this._reject("INVALID_PULL_RESPONSE");
        }
        return null;
    }

    _checkIdentityAndClock(res) {
        if (res.session_id !== this.sessionId) {
            this.state = "reconfirm_required";
            this.boundaries.push({ kind: "session_changed" });
            return {
                ok: false,
                outcome_kind: "session_changed",
                error_code: null,
                requires_resubscribe: true,
                requires_user_reconfirm: true,
                can_masquerade_via_csv: false
            };
        }
        if (res.subscription_id !== this.subscriptionId) {
            return this._reject("SUBSCRIPTION_MISMATCH", "subscription_not_found");
        }
        if (res.history_revision !== this.historyRevision) {
            this.state = "reconfirm_required";
            this.boundaries.push({ kind: "history_cleared" });
            return {
                ok: false,
                outcome_kind: "history_cleared",
                error_code: null,
                requires_resubscribe: true,
                requires_user_reconfirm: true,
                can_masquerade_via_csv: false
            };
        }
        const clockValid = checkClockContract(res.clock_source, res.time_source_role, res.time_unit);
        const clockMatches =
            res.clock_source === this.clockSource &&
            res.time_source_role === this.timeSourceRole &&
            res.time_unit === this.timeUnit;
        if (!clockValid || !clockMatches) {
            return this._reject("CLOCK_CONTRACT_MISMATCH");
        }
        if (!this.cursorRanks.has(res.cursor)) {
            return this._reject("UNKNOWN_CURSOR");
        }
        return null;
    }

    _validateBatchSamples(batch) {
        for (const sample of batch.samples) {
            if (!sample || typeof sample !== "object") return this._reject("INVALID_PULL_RESPONSE");
            const ch = this.channels.get(sample.channel_id);
            if (!ch) return this._reject("INVALID_PULL_RESPONSE");
            if (typeof sample.timestamp !== "number" || !Number.isFinite(sample.timestamp)) {
                return this._reject("INVALID_PULL_RESPONSE");
            }
            if (typeof sample.valid !== "boolean" || typeof sample.missing !== "boolean") {
                return this._reject("INVALID_PULL_RESPONSE");
            }
            if ((sample.missing && sample.valid) || (sample.valid && sample.value === null)) {
                return this._reject("INVALID_PULL_RESPONSE");
            }
            if (!isValidSampleValueForChannel(sample.value, ch.value_type)) {
                return this._reject("INVALID_SAMPLE_VALUE_TYPE");
            }
        }
        return null;
    }

    _validateBatchHeader(batch, res) {
        if (!batch || typeof batch !== "object" || !Array.isArray(batch.samples)) {
            return this._reject("INVALID_PULL_RESPONSE");
        }
        if (batch.session_id !== res.session_id || batch.subscription_id !== res.subscription_id) {
            return this._reject("INVALID_PULL_RESPONSE");
        }
        if (typeof batch.cursor !== "string" || !batch.cursor.trim()) {
            return this._reject("INVALID_PULL_RESPONSE");
        }
        if (typeof batch.atomic_sync_guaranteed !== "boolean") {
            return this._reject("INVALID_PULL_RESPONSE");
        }
        if (batch.atomic_sync_guaranteed === true) {
            return this._reject("UNSUPPORTED_ATOMIC_SYNC_CLAIM");
        }
        const validClock = checkClockContract(batch.clock_source, batch.time_source_role, batch.time_unit);
        const matchesSub =
            batch.clock_source === this.clockSource &&
            batch.time_source_role === this.timeSourceRole &&
            batch.time_unit === this.timeUnit;
        if (!validClock || !matchesSub) {
            return this._reject("CLOCK_CONTRACT_MISMATCH");
        }
        return this._validateBatchSamples(batch);
    }

    applyPull(envelope) {
        if (!envelope || envelope.ok !== true) {
            return this._applyError(envelope);
        }
        if (this.state !== "active") {
            return {
                ok: false,
                outcome_kind: this.state === "ended" ? "session_ended" : "cursor_expired",
                error_code: "CONTINUATION_INVALIDATED",
                requires_resubscribe: this.state !== "ended",
                requires_user_reconfirm: this.state === "reconfirm_required",
                can_masquerade_via_csv: false
            };
        }
        const res = envelope.result;
        const invErr = this._checkPollInvariants(res);
        if (invErr) return invErr;
        const idErr = this._checkIdentityAndClock(res);
        if (idErr) return idErr;
        if (res.poll_status === "timeout") {
            return {
                ok: true,
                outcome_kind: "timeout",
                error_code: null,
                missing_sample_count: null,
                retry_same_cursor_safe: true,
                requires_resubscribe: false,
                requires_user_reconfirm: false,
                can_masquerade_via_csv: false
            };
        }
        return this._commitBatches(res);
    }

    _stageBatch(batch, res, state) {
        const headerErr = this._validateBatchHeader(batch, res);
        if (headerErr) return headerErr;
        const key = `${batch.session_id}|${batch.subscription_id}|${batch.batch_seq}`;
        const digest = batchPayloadSignature(batch, this.channels);
        const existing = state.stagedDigests.get(key);
        if (existing !== undefined) {
            if (existing !== digest) return this._reject("BATCH_PAYLOAD_CONFLICT", "conflict");
            if (state.stagedBatchCursors.get(key) !== batch.cursor) return this._reject("INVALID_BATCH_CURSOR");
            const rank = state.stagedRanks.get(batch.cursor);
            if (rank <= state.reqRank || rank < state.prevRank) return this._reject("INVALID_BATCH_CURSOR");
            if (batch.cursor === this.currentCursor) state.reachedCurrent = true;
            state.prevRank = rank;
            state.pendingRetransmits.push(batch.batch_seq);
            return null;
        }
        if (!state.reachedCurrent) return this._reject("INVALID_CURSOR_TRANSITION");
        if (state.stagedHighest !== null && batch.batch_seq <= state.stagedHighest) {
            return this._reject("BATCH_SEQ_REGRESSION");
        }
        if (state.stagedHighest !== null && batch.batch_seq > state.stagedHighest + 1) {
            return this._reject("BATCH_SEQ_GAP");
        }
        if (state.stagedRanks.has(batch.cursor)) return this._reject("INVALID_BATCH_CURSOR");
        const newRank = state.stagedRanks.size;
        state.stagedRanks.set(batch.cursor, newRank);
        state.stagedBatchCursors.set(key, batch.cursor);
        state.stagedHighest = batch.batch_seq;
        state.stagedDigests.set(key, digest);
        state.prevRank = newRank;
        state.reachedCurrent = true;
        state.pendingNew.push({ key, digest, batch });
        return null;
    }

    _commitBatches(res) {
        if (res.batches.length === 0) {
            if (res.next_cursor !== res.cursor) return this._reject("INVALID_CURSOR_TRANSITION");
            const ended = res.poll_status === "session_ended";
            if (ended) this.state = "ended";
            return { ok: true, outcome_kind: ended ? "session_ended" : "batches", error_code: null, accepted_batch_seqs: [], retransmitted_batch_seqs: [], can_masquerade_via_csv: false };
        }
        if (res.batches[res.batches.length - 1].cursor !== res.next_cursor) {
            return this._reject("INVALID_BATCH_CURSOR");
        }

        const state = {
            stagedDigests: new Map(this.seenDigests),
            stagedRanks: new Map(this.cursorRanks),
            stagedBatchCursors: new Map(this.batchCursors),
            stagedHighest: this.highestAcceptedSeq,
            reqRank: this.cursorRanks.get(res.cursor),
            prevRank: this.cursorRanks.get(res.cursor),
            reachedCurrent: res.cursor === this.currentCursor,
            pendingNew: [],
            pendingRetransmits: []
        };
        for (const batch of res.batches) {
            const err = this._stageBatch(batch, res, state);
            if (err) return err;
        }

        for (const item of state.pendingNew) {
            this.seenDigests.set(item.key, item.digest);
            this.acceptedBatchSeqs.push(item.batch.batch_seq);
            this.acceptedSamples.push(...item.batch.samples);
        }
        this.retransmittedBatchSeqs.push(...state.pendingRetransmits);
        this.cursorRanks = state.stagedRanks;
        this.batchCursors = state.stagedBatchCursors;
        this.highestAcceptedSeq = state.stagedHighest;
        // 仅当包含新批次时推进游标，纯重传不得将 currentCursor 向后倒退
        if (state.pendingNew.length > 0) {
            this.currentCursor = res.next_cursor;
        }

        const ended = res.poll_status === "session_ended";
        if (ended) this.state = "ended";
        return {
            ok: true,
            outcome_kind: ended ? "session_ended" : "batches",
            error_code: null,
            accepted_batch_seqs: state.pendingNew.map((item) => item.batch.batch_seq),
            retransmitted_batch_seqs: state.pendingRetransmits,
            can_masquerade_via_csv: false
        };
    }
}

function validateManifest(manifest) {
    assert.strictEqual(manifest.schema_version, SCHEMA_VERSION);
    assert.strictEqual(manifest.upstream_baseline.commit, UPSTREAM_BASELINE_COMMIT);
    assert.strictEqual(manifest.upstream_baseline.interface_status, "baseline_48c61bce");
    assert.strictEqual(manifest.proposed_extension.interface_status, "proposed");
    assert.strictEqual(manifest.proposed_extension.implemented_in_baseline, false);
    assert.strictEqual(manifest.legacy_guardrails.forbid_csv_polling_as_realtime, true);
    for (const item of manifest.proposed_extension.methods) {
        assert.match(item.name, METHOD_NAME_RE, `方法名须满足上游 AgentBridge 正则：${item.name}`);
        assert.strictEqual(item.interface_status, "proposed");
    }
}

function validateSubscriptionFixture(fixture) {
    assert.strictEqual(fixture.upstream_baseline_commit, UPSTREAM_BASELINE_COMMIT);
    assert.strictEqual(fixture.interface_status, "proposed");
    const sub = fixture.subscribe.response.result;
    assert.strictEqual(sub.independent_of_chart_ui, true, "独立订阅必须 independent_of_chart_ui=true");
    assertClockContract(sub.session.clock_source, sub.session.time_source_role, sub.session.time_unit, "subscribe.session");
    assert.ok(sub.channels.some((ch) => ch.chart_visible === true), "应包含图表可见通道");
    assert.ok(sub.channels.some((ch) => ch.chart_visible === false), "应包含隐藏通道");

    const verifier = new BridgeContinuationVerifier(sub);
    const pullOutcome = verifier.applyPull(fixture.pull.response);
    assert.strictEqual(pullOutcome.ok, true);
    assert.strictEqual(pullOutcome.outcome_kind, "batches");

    const hq = fixture.history_query;
    assert.strictEqual(hq.request.method, "lab.history.query");
    assert.strictEqual(hq.response.result.session_id, sub.session.session_id);
    assert.strictEqual(hq.response.result.subscription_id, sub.subscription_id);
    assert.strictEqual(hq.response.result.history_revision, sub.history_revision);
    assertClockContract(
        hq.response.result.clock_source,
        hq.response.result.time_source_role,
        hq.response.result.time_unit,
        "history_query.result"
    );

    const unsub = fixture.unsubscribe;
    assert.strictEqual(unsub.request.method, "lab.unsubscribe");
    assert.strictEqual(unsub.response.result.subscription_id, sub.subscription_id);
    assert.strictEqual(unsub.response.result.released, true);
    assert.strictEqual(unsub.response.result.other_consumers_affected, false);
    assert.strictEqual(unsub.response.result.sampling_stopped, false);
}

function buildReplayedVerifier(subResult, stepsById, stepIds) {
    const verifier = new BridgeContinuationVerifier(subResult);
    for (const stepId of stepIds) {
        const outcome = verifier.applyPull(stepsById.get(stepId).response);
        assert.strictEqual(outcome.ok, true, `预热步骤 ${stepId} 应成功`);
    }
    return verifier;
}

function validateRetransmitFixture(fixture) {
    const stepsById = new Map(fixture.pull_sequence.map((step) => [step.step_id, step]));
    const allStepIds = fixture.pull_sequence.map((step) => step.step_id);
    const verifier = buildReplayedVerifier(fixture.subscribe_response.result, stepsById, allStepIds);

    const expected = fixture.expected;
    assert.deepStrictEqual(verifier.acceptedBatchSeqs, expected.accepted_batch_seqs);
    assert.deepStrictEqual(verifier.retransmittedBatchSeqs, expected.retransmitted_batch_seqs);
    assert.strictEqual(verifier.retransmittedBatchSeqs.length, expected.retransmit_count);
    assert.strictEqual(verifier.currentCursor, expected.final_cursor);
    assert.strictEqual(verifier.acceptedSamples.length, expected.total_sample_count);

    const currentSamples = verifier.acceptedSamples.filter((s) => s.channel_id === "motor_current");
    assert.deepStrictEqual(currentSamples.map((s) => s.timestamp), expected.motor_current_timestamps);
    assert.deepStrictEqual(currentSamples.map((s) => s.value), expected.motor_current_values);

    const conflictOutcome = verifier.applyPull(fixture.conflicting_retransmit_case.response);
    assert.strictEqual(conflictOutcome.ok, false);
    assert.strictEqual(conflictOutcome.outcome_kind, "conflict");
    assert.strictEqual(verifier.acceptedSamples.length, expected.total_sample_count);
    assert.strictEqual(verifier.currentCursor, expected.final_cursor);
    return {
        acceptedBatchSeqs: verifier.acceptedBatchSeqs,
        retransmittedBatchSeqs: verifier.retransmittedBatchSeqs,
        totalSampleCount: verifier.acceptedSamples.length
    };
}

function validateErrorCase(entry, subResult, stepsById, allStepIds) {
    assert.ok(
        entry.interface_status === "baseline_48c61bce" || entry.interface_status === "proposed",
        `${entry.case_id}: 必须显式区分 baseline_48c61bce 与 proposed`
    );
    const exp = entry.expected;
    if (entry.request.method === "capabilities") {
        const cap = classifyCapabilities(entry.response);
        assert.strictEqual(cap.realtime_supported, exp.realtime_supported, entry.case_id);
        assert.strictEqual(cap.outcome_kind, exp.outcome_kind, entry.case_id);
        assert.strictEqual(cap.can_masquerade_via_csv, false, entry.case_id);
        assert.strictEqual(cap.offline_recording_allowed, true, entry.case_id);
        if (exp.error_code !== undefined) assert.strictEqual(cap.error_code, exp.error_code, entry.case_id);
        if (exp.missing_realtime_methods) {
            assert.deepStrictEqual(cap.missing_realtime_methods, exp.missing_realtime_methods, entry.case_id);
        }
        if (exp.legacy_snapshot_methods) {
            assert.deepStrictEqual(cap.legacy_snapshot_methods, exp.legacy_snapshot_methods, entry.case_id);
        }
        return entry.case_id;
    }
    const verifier = buildReplayedVerifier(subResult, stepsById, allStepIds);
    const beforeCursor = verifier.currentCursor;
    const outcome = verifier.applyPull(entry.response);
    assert.strictEqual(outcome.ok, exp.ok, entry.case_id);
    assert.strictEqual(outcome.outcome_kind, exp.outcome_kind, entry.case_id);
    assert.strictEqual(outcome.error_code ?? null, exp.error_code ?? null, entry.case_id);
    assert.strictEqual(outcome.missing_sample_count ?? null, exp.missing_sample_count ?? null, entry.case_id);
    assert.strictEqual(outcome.retry_same_cursor_safe, exp.retry_same_cursor_safe, entry.case_id);
    assert.strictEqual(outcome.requires_resubscribe, exp.requires_resubscribe, entry.case_id);
    assert.strictEqual(outcome.requires_user_reconfirm, exp.requires_user_reconfirm, entry.case_id);
    assert.strictEqual(outcome.can_masquerade_via_csv, false, entry.case_id);
    if (exp.boundary_kind) assert.strictEqual(outcome.boundary_kind, exp.boundary_kind, entry.case_id);
    if (exp.cursor_unchanged) assert.strictEqual(verifier.currentCursor, beforeCursor, entry.case_id);
    return entry.case_id;
}

function validateNegativeCase(entry, subResult, stepsById) {
    assert.strictEqual(entry.interface_status, "proposed", entry.case_id);
    const verifier = buildReplayedVerifier(subResult, stepsById, entry.setup_step_ids || []);
    const envelope = entry.replay_step_id ? stepsById.get(entry.replay_step_id).response : entry.response;
    const outcome = verifier.applyPull(envelope);
    const exp = entry.expected;
    assert.strictEqual(outcome.ok, exp.ok, entry.case_id);
    assert.strictEqual(outcome.outcome_kind, exp.outcome_kind, entry.case_id);
    assert.strictEqual(outcome.error_code ?? null, exp.error_code ?? null, entry.case_id);
    assert.strictEqual(verifier.currentCursor, exp.current_cursor, entry.case_id);
    assert.deepStrictEqual(verifier.acceptedBatchSeqs, exp.accepted_batch_seqs, entry.case_id);
    assert.strictEqual(verifier.retransmittedBatchSeqs.length, exp.retransmit_count, entry.case_id);
    if (exp.state) assert.strictEqual(verifier.state, exp.state, entry.case_id);
    if (exp.boundary_count !== undefined) assert.strictEqual(verifier.boundaries.length, exp.boundary_count, entry.case_id);
    return entry.case_id;
}

function validateContractBundle(bundle = loadContractBundle()) {
    validateManifest(bundle.manifest);
    validateSubscriptionFixture(bundle.subscriptionAndPull);
    const rt = bundle.retransmitAndSameTimestamp;
    const retransmitSummary = validateRetransmitFixture(rt);
    const stepsById = new Map(rt.pull_sequence.map((step) => [step.step_id, step]));
    const allStepIds = rt.pull_sequence.map((step) => step.step_id);
    const verifiedCases = bundle.errorsAndLegacy.cases.map((entry) =>
        validateErrorCase(entry, rt.subscribe_response.result, stepsById, allStepIds)
    );
    const verifiedNegativeCases = bundle.negativeContractCases.cases.map((entry) =>
        validateNegativeCase(entry, rt.subscribe_response.result, stepsById)
    );
    return {
        ok: true,
        schema_version: SCHEMA_VERSION,
        upstream_baseline_commit: UPSTREAM_BASELINE_COMMIT,
        retransmit: retransmitSummary,
        verified_error_and_legacy_cases: verifiedCases,
        verified_negative_cases: verifiedNegativeCases
    };
}

if (require.main === module) {
    const summary = validateContractBundle();
    process.stdout.write(`${JSON.stringify(summary, null, 2)}\n`);
}

module.exports = {
    SCHEMA_VERSION,
    UPSTREAM_BASELINE_COMMIT,
    METHOD_NAME_RE,
    PROPOSED_REALTIME_METHODS,
    LEGACY_SNAPSHOT_METHODS,
    CLOCK_SOURCE_ROLES,
    CLOCK_SOURCE_ALLOWED_UNITS,
    loadContractBundle,
    batchPayloadSignature,
    classifyCapabilities,
    classifyBridgeError,
    BridgeContinuationVerifier,
    validateContractBundle
};
