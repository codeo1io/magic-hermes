#!/usr/bin/env node
import { createHash, randomUUID } from "node:crypto";
import {
  existsSync,
  mkdirSync,
  readFileSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { register } from "node:module";
import { homedir, tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { createInterface } from "node:readline";
import { pathToFileURL } from "node:url";

const CONTEXT_MARKER = "<!-- magic-hermes:context -->";
const compat = JSON.parse(
  readFileSync(new URL("../magic_context_compat.json", import.meta.url), "utf8")
);
const SUPPORTED_SERIES = compat.supported_series;
const TESTED_VERSION = compat.tested_version;
if (
  !Array.isArray(SUPPORTED_SERIES) ||
  SUPPORTED_SERIES.length !== 2 ||
  !SUPPORTED_SERIES.every((part) => Number.isInteger(part) && part >= 0) ||
  typeof TESTED_VERSION !== "string"
) {
  throw new Error("Invalid magic-hermes Magic Context compatibility manifest");
}

function packageCandidates() {
  const candidates = [];
  if (process.env.MAGIC_CONTEXT_PACKAGE_ROOT) {
    candidates.push(process.env.MAGIC_CONTEXT_PACKAGE_ROOT);
  }
  const home = homedir();
  const dataHome = process.env.XDG_DATA_HOME
    ? resolve(process.env.XDG_DATA_HOME)
    : join(home, ".local", "share");
  candidates.push(
    // Hermes-owned root managed by `magic-hermes install` — checked before
    // foreign homes so the validated version wins.
    join(dataHome, "magic-hermes", "node_modules", "@cortexkit", "pi-magic-context"),
    join(home, ".pi", "agent", "npm", "node_modules", "@cortexkit", "pi-magic-context"),
    join(home, ".config", "opencode", "node_modules", "@cortexkit", "pi-magic-context")
  );
  for (const base of [process.cwd(), dirname(process.argv[1] || process.cwd())]) {
    let current = resolve(base);
    for (;;) {
      candidates.push(join(current, "node_modules", "@cortexkit", "pi-magic-context"));
      const parent = dirname(current);
      if (parent === current) {
        break;
      }
      current = parent;
    }
  }
  return [...new Set(candidates)];
}

function locatePackage() {
  for (const root of packageCandidates()) {
    if (existsSync(join(root, "package.json")) && existsSync(join(root, "dist", "index.js"))) {
      return root;
    }
  }
  throw new Error(
    "@cortexkit/pi-magic-context was not found. Install Magic Context for Pi " +
    "or set MAGIC_CONTEXT_PACKAGE_ROOT to its package directory."
  );
}

function versionNotice(version) {
  const match = String(version).match(
    /^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?(?:[+][0-9A-Za-z.-]+)?$/
  );
  if (
    !match ||
    Number(match[1]) !== SUPPORTED_SERIES[0] ||
    Number(match[2]) !== SUPPORTED_SERIES[1]
  ) {
    return (
      "Magic Context " + version +
      " is outside the " + SUPPORTED_SERIES.join(".") +
      ".x series validated with " + TESTED_VERSION +
      "; proceeding without version restriction " +
      "(compatibility is enforced by required runtime symbols)"
    );
  }
  return "";
}

const packageRoot = locatePackage();
const packageJson = JSON.parse(readFileSync(join(packageRoot, "package.json"), "utf8"));
const versionWarning = versionNotice(packageJson.version);
if (versionWarning) {
  process.stderr.write("magic-hermes: " + versionWarning + "\n");
}
const adapterPath = join(packageRoot, "dist", "index.js");
process.env.MAGIC_HERMES_ADAPTER_URL = pathToFileURL(adapterPath).href;
register("./loader.mjs", import.meta.url);
const adapter = await import(process.env.MAGIC_HERMES_ADAPTER_URL + "?magic-hermes=1");
const mc = (name) => {
  const value = adapter["__mh_" + name];
  if (value === undefined) {
    throw new Error(
      "Magic Context " + packageJson.version + " does not expose required runtime symbol " + name
    );
  }
  return value;
};

// OPS-03: boot bind executed after lock-helper declarations below

// OPS-03 (2026-10-17): boot-bind contention guard. The shared context.db is
// ~7.8GB with WAL checkpoint storms; every runtime bind runs migrations /
// write txns on open, and concurrent binds (cron wave windows, multi-session
// startup bursts) exceed the adapter's hard-clamped 5000ms boot busy-timeout
// → `storage unavailable: database is locked` → sidecar exits 1 → MC
// disabled for the run (live 2026-10-17 15:15–16:48Z: 4 cascades from 8
// lock events). Two guards, both bridge-side because the plugin's
// BOOT_SQLITE_BUSY_TIMEOUT_MS cannot be raised by callers (verified 0.49.5/
// 0.49.8/0.49.10 — a version bump is a dead end):
//   1. cross-process bind mutex (flock on <dbPath>.bindlock): at most ONE
//      runtime performs the migration-writing open at a time; the others
//      wait, which alone removes most contention;
//   2. bounded retry with cooldown-aware backoff on transient lock errors:
//      even under the mutex, a long external writer (cron scheduler WAL
//      checkpoint, 20s+ holds observed) can still collide — retry up to
//      BIND_ATTEMPTS times before failing the bind.
// Failure stays fail-loud (throw) — a run that cannot bind degrades to MC
// disabled, never a silent wrong-context fallback.
//
// MIRRORED below by acquireBindLockAsync/runDeferredBind (the doctor
// role's deferred bind, plan U1): keep the mutex semantics, graces,
// 90s deadline, transient-lock regex, and backoff shape in lockstep
// with this battle-deployed variant — the plan's named mitigation for
// sync/async drift (a future edit here must land there too).
function openDatabaseWithLockGuard() {
  const dbPath = process.env.MAGIC_CONTEXT_DB_PATH || "";
  const opts = dbPath ? { dbPath } : {};
  const attempts = bindAttempts();
  let lastError = null;
  for (let attempt = 1; attempt <= attempts; attempt++) {
    // Guard 1: cross-process bind mutex via atomic mkdir. Keep the lock
    // beside the durable DB (never under a scratch reaper). Dead-owner
    // locks are reclaimed only after a publication grace; live holders
    // are never broken merely because a slow DB open exceeds a timeout.
    // The lock must live beside the durable DB. A scratch/tmp lock can be
    // reaped while held, causing ENOENT writing pid and overlapping binds.
    const dataHome = process.env.XDG_DATA_HOME
      ? resolve(process.env.XDG_DATA_HOME)
      : join(homedir(), ".local", "share");
    const lockPath = (dbPath || join(dataHome, "cortexkit", "magic-context", "context.db")) + ".bindlock";
    mkdirSync(dirname(lockPath), { recursive: true });
    const bindToken = acquireBindLock(lockPath);
    let retryDelayMs = 0;
    try {
      return mc("openDatabase")(opts);
    } catch (err) {
      lastError = err;
      const transient = /database is locked|SQLITE_BUSY|storage unavailable/i.test(
        String(err && err.message ? err.message : err)
      );
      process.stderr.write(
        "magic-hermes: openDatabase attempt " + attempt + "/" + attempts +
        " failed" + (transient ? " (transient lock)" : "") + ": " +
        String(err && err.message ? err.message : err) + "\n"
      );
      if (!transient || attempt === attempts) {
        break;
      }
      // Record cooldown here; never sleep while holding the bind mutex.
      retryDelayMs = Math.min(15000, 2000 * Math.pow(2, attempt - 1));
    } finally {
      releaseBindLock(lockPath, bindToken);
    }
    if (retryDelayMs) sleepSync(retryDelayMs);
  }
  throw lastError;
}

// Atomic mkdir mutex with a 30s mkdir-to-pid publication grace.
// Never reclaim a lock whose holder PID is still alive.
// Async mirror: acquireBindLockAsync below (250ms event-loop-yielding
// poll, per-poll deadline re-evaluation) — keep graces, token fencing,
// and holder-death reap identical here.
function acquireBindLock(lockPath) {
  const deadline = Date.now() + 90000;
  for (;;) {
    try {
      mkdirSync(lockPath);
      // Write OUR pid inside the lock so waiters can break it if we die
      // mid-open (holder-death detection), and so the stale-age breaker
      // has a hard identity to attribute the break to.
      // A random per-acquisition token fences a delayed release from deleting
      // a successor's lock after an interrupted/recovered bind.
      const token = randomUUID();
      writeFileSync(join(lockPath, "pid"), `${process.pid} ${token}\n`);
      return token;
    } catch (err) {
      if (err && err.code !== "EEXIST") {
        throw err;
      }
    }
    // A newly-created directory briefly has no pid file. Do not mistake
    // that publication window for a dead owner and delete its live lock.
    let holderPid = NaN;
    let mtimeMs = 0;
    try {
      const holder = readFileSync(join(lockPath, "pid"), "utf8");
      holderPid = parseInt(holder.trim(), 10);
    } catch {}
    try {
      mtimeMs = statSync(lockPath).mtimeMs;
    } catch {
      continue; // vanished between EEXIST and stat: retry immediately
    }
    // process.kill(pid, 0) THROWS ESRCH for a dead pid (it does not return
    // false) — wrap or a holder-death break crashes the binder itself.
    let holderAlive = false;
    if (Number.isFinite(holderPid)) {
      try {
        process.kill(holderPid, 0);
        holderAlive = true;
      } catch (err) {
        holderAlive = err && err.code !== "ESRCH";
      }
    }
    const ageMs = Date.now() - mtimeMs;
    // Never reap a live holder, even if I/O pressure makes its bind slow.
    // Under severe I/O pressure, publishing pid after mkdir can stall;
    // allow 30s when pid is absent, 5s for a confirmed dead PID.
    const stale = !holderAlive && ageMs > (Number.isFinite(holderPid) ? 5000 : 30000);
    if (stale) {
      try {
        rmSync(lockPath, { recursive: true, force: true });
      } catch {}
      continue;
    }
    if (Date.now() >= deadline) {
      throw new Error(
        "bind mutex acquisition timed out after 90s (" + lockPath + ")"
      );
    }
    sleepSync(250);
  }
}

function releaseBindLock(lockPath, token) {
  // The lock may have been recovered/replaced while a slow binder was
  // unwinding. Only its exact acquisition token may release it.
  if (!token) return;
  try {
    const owner = readFileSync(join(lockPath, "pid"), "utf8").trim();
    if (owner !== `${process.pid} ${token}`) return;
    rmSync(lockPath, { recursive: true, force: true });
  } catch {}
}

// Synchronous sleep (Node has no built-in sleepSync; Atomics.wait on a
// dummy SharedArrayBuffer blocks the thread for the timeout without
// spinning or external deps).
function sleepSync(ms) {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
}

// Timer-based sleep for the deferred-bind role (plan 2026-10-31 unit U1):
// yields the event loop — unlike sleepSync's Atomics.wait, which would
// block the RPC loop even inside a background promise — and unrefs the
// timer so a cancelled wait never holds the process open after stdin
// closes.
function sleepAsync(ms) {
  return new Promise((resolveSleep) => {
    const timer = setTimeout(resolveSleep, ms);
    if (typeof timer.unref === "function") {
      timer.unref();
    }
  });
}

function bindAttempts() {
  const raw = parseInt(process.env.MAGIC_CONTEXT_BIND_ATTEMPTS || "", 10);
  if (Number.isFinite(raw) && raw >= 1 && raw <= 10) {
    return raw;
  }
  return 4;
}

// --- deferred-bind role machinery (plan unit U1; doctor sidecar only) -----
//
// Mode 1 of finding c7d63424: the doctor sidecar's hello was blocked by
// the module-load shared-store bind, which legally exceeds the 60 s
// handshake cap on the contended ~9.8 GB store — a hard FAIL despite a
// healthy capability. With MAGIC_HERMES_DEFER_BIND=1 the sidecar serves
// RPC before the bind resolves; hello answers immediately with a
// bind_state; the doctor RPC awaits the bind bounded by the caller's
// bind_wait_s (remaining doctor budget minus margin) and degrades
// honestly to the skipped:bind-contention family on expiry or transient
// contention. Fence/non-transient failures rethrow the module-load-path
// error composition so the typed lane-skew FAIL lane still fires. The
// session path (no flag) keeps the synchronous bind byte-identical (R5).

// Async mirror of acquireBindLock: identical mutex semantics — atomic
// mkdir, pid+token publication, 30 s publication / 5 s death graces,
// never reaping a live holder, token-fenced release in releaseBindLock
// (shared with the sync path) — but the 250 ms wait poll yields the
// event loop, and the deadline is re-evaluated every poll so the doctor
// call's bind_wait_s cap can tighten an in-flight wait.
async function acquireBindLockAsync(lockPath, controller) {
  const enteredAt = Date.now();
  for (;;) {
    controller._checkpoint();
    try {
      mkdirSync(lockPath);
      // Write OUR pid inside the lock so waiters can break it if we die
      // mid-open (holder-death detection), and so the stale-age breaker
      // has a hard identity to attribute the break to. A random
      // per-acquisition token fences a delayed release from deleting a
      // successor's lock after an interrupted/recovered bind.
      const token = randomUUID();
      writeFileSync(join(lockPath, "pid"), `${process.pid} ${token}\n`);
      return token;
    } catch (err) {
      if (err && err.code !== "EEXIST") {
        throw err;
      }
    }
    // A newly-created directory briefly has no pid file. Do not mistake
    // that publication window for a dead owner and delete its live lock.
    let holderPid = NaN;
    let mtimeMs = 0;
    try {
      const holder = readFileSync(join(lockPath, "pid"), "utf8");
      holderPid = parseInt(holder.trim(), 10);
    } catch {}
    try {
      mtimeMs = statSync(lockPath).mtimeMs;
    } catch {
      continue; // vanished between EEXIST and stat: retry immediately
    }
    // process.kill(pid, 0) THROWS ESRCH for a dead pid (it does not
    // return false) — wrap or a holder-death break crashes the binder.
    let holderAlive = false;
    if (Number.isFinite(holderPid)) {
      try {
        process.kill(holderPid, 0);
        holderAlive = true;
      } catch (err) {
        holderAlive = err && err.code !== "ESRCH";
      }
    }
    const ageMs = Date.now() - mtimeMs;
    // Never reap a live holder, even if I/O pressure makes its bind slow.
    const stale = !holderAlive && ageMs > (Number.isFinite(holderPid) ? 5000 : 30000);
    if (stale) {
      try {
        rmSync(lockPath, { recursive: true, force: true });
      } catch {}
      continue;
    }
    const cap = controller._capDeadlineMs;
    const deadline = cap !== null ? cap : enteredAt + 90000;
    if (Date.now() >= deadline) {
      const waitedS = Math.max(1, Math.round((Date.now() - enteredAt) / 1000));
      const err = new Error(
        `bind mutex acquisition timed out after ${waitedS}s (${lockPath})`
      );
      err.bindContention = true;
      throw err;
    }
    await sleepAsync(250);
  }
}

// Async mirror of openDatabaseWithLockGuard with the same algorithm,
// stderr attempt lines, transient-lock regex, backoff shape, and
// release-before-cooldown discipline (the sync path above stays the
// battle-deployed session boot). Doctor-role differences, per plan U1:
//   - the mutex deadline is re-evaluated per poll (acquireBindLockAsync)
//     and the whole loop runs under controller checkpoints, so the
//     bind derives its budget from the caller-passed bind_wait_s, never
//     outrunning the verdict budget;
//   - a null openDatabase return composes EXACTLY the module-load-path
//     fence error (lastFenceDiagnostic included) so the rethrown
//     sentence reaches the doctor RPC error channel byte-compatibly;
//   - transient-family exhaustion is classified bindContention (the
//     degraded lane — load, not corruption); fence and non-transient
//     errors rethrow for the typed FAIL lanes.
async function runDeferredBind(controller) {
  const dbPath = process.env.MAGIC_CONTEXT_DB_PATH || "";
  const opts = dbPath ? { dbPath } : {};
  const attempts = bindAttempts();
  let lastError = null;
  for (let attempt = 1; attempt <= attempts; attempt++) {
    controller._checkpoint();
    const dataHome = process.env.XDG_DATA_HOME
      ? resolve(process.env.XDG_DATA_HOME)
      : join(homedir(), ".local", "share");
    const lockPath = (dbPath || join(dataHome, "cortexkit", "magic-context", "context.db")) + ".bindlock";
    mkdirSync(dirname(lockPath), { recursive: true });
    const bindToken = await acquireBindLockAsync(lockPath, controller);
    let retryDelayMs = 0;
    try {
      const opened = mc("openDatabase")(opts);
      if (opened == null) {
        // Schema-fence / migration refusal: same composition as the
        // module-load path below (R3).
        throw new Error(
          "Magic Context refused to open its shared context database. " +
          lastFenceDiagnostic()
        );
      }
      db = opened;
      controller.handle = opened;
      controller.state = "bound";
      controller._settle();
      return;
    } catch (err) {
      if (err && (err.bindCancelled || err.bindContention)) {
        throw err;
      }
      lastError = err;
      const transient = /database is locked|SQLITE_BUSY|storage unavailable/i.test(
        String(err && err.message ? err.message : err)
      );
      process.stderr.write(
        "magic-hermes: openDatabase attempt " + attempt + "/" + attempts +
        " failed" + (transient ? " (transient lock)" : "") + ": " +
        String(err && err.message ? err.message : err) + "\n"
      );
      if (!transient) {
        throw err;
      }
      if (attempt < attempts) {
        // Record cooldown here; never sleep while holding the bind mutex.
        retryDelayMs = Math.min(15000, 2000 * Math.pow(2, attempt - 1));
      }
    } finally {
      releaseBindLock(lockPath, bindToken);
    }
    if (retryDelayMs) {
      await sleepAsync(retryDelayMs);
    }
  }
  // Attempts exhausted on the transient-lock family: load contention,
  // not store corruption — the degraded lane (plan U1 classification).
  if (lastError !== null) {
    lastError.bindContention = true;
    throw lastError;
  }
  throw new Error("deferred bind exhausted attempts without a result");
}

function createDeferredBindController() {
  // State machine: pending -> bound (handle set, module-scope db
  // assigned) | failed (failure stored). A cancelled controller stays
  // pending — the sidecar is exiting and no verdict depends on it.
  const controller = {
    state: "pending",
    handle: null,
    failure: null,
    contentionDetail: null,
    settled: null,
    _resolveSettled: null,
    _capDeadlineMs: null,
    _cancelled: false,
  };
  controller.settled = new Promise((resolveSettled) => {
    controller._resolveSettled = resolveSettled;
  });
  controller._settle = () => {
    controller._resolveSettled();
  };
  controller._checkpoint = () => {
    if (controller._cancelled) {
      const stopped = new Error(
        "deferred bind cancelled (sidecar input closed)"
      );
      stopped.bindCancelled = true;
      throw stopped;
    }
    const cap = controller._capDeadlineMs;
    if (cap !== null && Date.now() >= cap) {
      const expired = new Error(
        "deferred bind budget expired before the shared-store bind resolved"
      );
      expired.bindContention = true;
      throw expired;
    }
  };
  controller.tightenDeadline = (deadlineMs) => {
    if (
      controller._capDeadlineMs === null ||
      deadlineMs < controller._capDeadlineMs
    ) {
      controller._capDeadlineMs = deadlineMs;
    }
  };
  controller.cancel = () => {
    controller._cancelled = true;
    controller._settle();
  };
  controller.start = () => {
    runDeferredBind(controller).then(
      () => {},
      (err) => {
        if (err && err.bindCancelled) {
          controller._settle();
          return;
        }
        controller.failure = err instanceof Error ? err : new Error(String(err));
        controller.contentionDetail = err && err.bindContention
          ? String((err && err.message) || err)
          : null;
        controller.state = "failed";
        controller._settle();
      }
    );
  };
  return controller;
}

function currentBindState() {
  return DEFER_BIND && deferredBindController !== null
    ? deferredBindController.state
    : "bound";
}

// Deferred-bind role fork (plan unit U1): the doctor's sidecar spawn
// sets MAGIC_HERMES_DEFER_BIND=1 and serves RPC while the bind runs in
// the background controller; every other spawn (sessions, install
// verification) keeps the synchronous bind-before-serve boot below
// byte-identical (R5).
const DEFER_BIND = process.env.MAGIC_HERMES_DEFER_BIND === "1";

let db = null;
let deferredBindController = null;

if (DEFER_BIND) {
  deferredBindController = createDeferredBindController();
  // Yield one macrotask before starting the bind (d-cor0): with the
  // mutex free, runDeferredBind's openDatabase is synchronous and
  // would otherwise resume off the acquire microtask — ahead of any
  // stdin "line" macrotask — making a buffered hello's latency equal
  // the open duration. A hello already buffered is a poll-phase event
  // and is served before this check-phase callback runs (R1: hello
  // completes without waiting for the bind, mutex-free case included).
  setImmediate(() => deferredBindController.start());
} else {
  db = openDatabaseWithLockGuard();
  if (!db) {
    throw new Error(
      "Magic Context refused to open its shared context database. " +
      lastFenceDiagnostic()
    );
  }
}

function lastFenceDiagnostic() {
  // openDatabase() returns null on a schema-fence or migration-on-open
  // refusal; the actionable line ("migration lane vN is newer than this
  // binary supports (max vM); update or unpin Magic Context with 'npx
  // @cortexkit/magic-context@latest doctor --force'") is written to the
  // upstream file log only, never stderr. Quote its tail so the host's
  // error message carries the remedy instead of a generic refusal.
  const logPaths = [
    process.env.MAGIC_CONTEXT_LOG_PATH,
    join(tmpdir(), "hermes", "magic-context", "magic-context.log"),
    join(tmpdir(), "pi", "magic-context", "magic-context.log"),
    join(tmpdir(), "opencode", "magic-context", "magic-context.log"),
  ].filter(Boolean);
  for (const p of logPaths) {
    try {
      if (!existsSync(p)) continue;
      const text = readFileSync(p, "utf8");
      const idx = text.lastIndexOf("storage fatal");
      if (idx !== -1) {
        const line = text.slice(idx).split("\n", 1)[0];
        return `Reason (from ${p}): ${line}`;
      }
    } catch {}
  }
  return "No storage-fatal diagnostic found in the Magic Context log.";
}

const sessions = new Map();

const CORE_REQUIRED_SYMBOLS = [
  "openDatabase",
  "loadPiConfig",
  "resolveProjectIdentityForSession",
  "ensureProjectRegisteredFromPiDirectory",
  "registerMagicContextTools",
  "convertEntriesToRawMessages",
  "indexMessagesAfterOrdinal",
  "createScheduler",
  "createTagger",
  "createPiTranscript",
  "tagTranscript",
  "getPendingOps",
  "applyPendingOperations",
  "resolveHistorianFromConfig",
  "checkCompartmentTrigger",
  "acquireCompartmentLease",
  "releaseCompartmentLease",
  "resolveModelCacheTtl"
];

function missingSymbols(names) {
  return names.filter((name) => adapter["__mh_" + name] === undefined);
}

const missingCoreSymbols = missingSymbols(CORE_REQUIRED_SYMBOLS);
if (missingCoreSymbols.length > 0) {
  throw new Error(
    "Magic Context " + packageJson.version +
    " is missing required magic-hermes runtime symbols: " +
    missingCoreSymbols.join(", ")
  );
}

// Adapter shim: Magic Context 0.44.x removed resolveCacheTtl in favor of
// resolveModelCacheTtl(config, modelKey) -> {value, source, modelKey} and
// made unset-config resolution model-aware (its own session resolution no
// longer falls back to a flat "5m"). magic-hermes session policy needs the
// 0.43 string contract, so restore it here on top of the 0.44 primitive.
// resolveModelCacheTtl is in CORE_REQUIRED_SYMBOLS: if upstream removes the
// primitive, startup fails loud at the check above instead of mid-session.
function resolveCacheTtl(cacheTtl, modelKey) {
  if (typeof cacheTtl === "string") {
    return cacheTtl;
  }
  return adapter.__mh_resolveModelCacheTtl(cacheTtl, modelKey).value;
}

function textContent(value) {
  if (typeof value === "string") {
    return value;
  }
  if (!Array.isArray(value)) {
    return value == null ? "" : JSON.stringify(value);
  }
  const parts = [];
  for (const item of value) {
    if (typeof item === "string") {
      parts.push(item);
    } else if (item && typeof item === "object" && item.type === "text") {
      parts.push(String(item.text || ""));
    } else if (item && typeof item === "object" && item.type === "image_url") {
      parts.push("[image]");
    }
  }
  return parts.join("\n");
}

function normalizeTimestampMs(value) {
  if (typeof value === "number" && Number.isFinite(value)) {
    return value > 1e11 ? value : value * 1000;
  }
  if (typeof value !== "string" || !value.trim()) {
    return undefined;
  }
  const trimmed = value.trim();
  if (/^[0-9]+(?:[.][0-9]+)?$/.test(trimmed)) {
    const numeric = Number(trimmed);
    if (Number.isFinite(numeric)) {
      return numeric > 1e11 ? numeric : numeric * 1000;
    }
  }
  const parsed = Date.parse(trimmed);
  return Number.isFinite(parsed) ? parsed : undefined;
}

function safeArguments(value) {
  if (value && typeof value === "object") {
    return value;
  }
  if (typeof value !== "string") {
    return {};
  }
  try {
    const parsed = JSON.parse(value);
    return parsed && typeof parsed === "object" ? parsed : { value };
  } catch {
    return { raw: value };
  }
}

function canonicalMessage(message) {
  const role = String(message?.role || "");
  const base = {
    role,
    content: textContent(message?.content)
  };
  if (role === "assistant") {
    base.tool_calls = Array.isArray(message.tool_calls)
      ? message.tool_calls.map((call) => ({
          id: String(call?.id || ""),
          name: String(call?.function?.name || call?.name || ""),
          arguments: call?.function?.arguments ?? call?.arguments ?? {}
        }))
      : [];
  }
  if (role === "tool") {
    base.tool_call_id = String(message.tool_call_id || "");
    base.name = String(message.name || "");
  }
  return base;
}

function signature(message) {
  return createHash("sha256")
    .update(JSON.stringify(canonicalMessage(message)))
    .digest("hex");
}

function toPiMessage(message) {
  const role = String(message.role || "");
  const timestamp = normalizeTimestampMs(message.timestamp);
  const temporal = timestamp === undefined ? {} : { timestamp };
  if (role === "user") {
    return { role: "user", content: textContent(message.content), ...temporal };
  }
  if (role === "assistant") {
    const content = [];
    const text = textContent(message.content);
    if (text) {
      content.push({ type: "text", text });
    }
    for (const call of Array.isArray(message.tool_calls) ? message.tool_calls : []) {
      content.push({
        type: "toolCall",
        id: String(call?.id || ""),
        name: String(call?.function?.name || call?.name || ""),
        arguments: safeArguments(call?.function?.arguments ?? call?.arguments)
      });
    }
    return { role: "assistant", content, ...temporal };
  }
  if (role === "tool") {
    return {
      role: "toolResult",
      toolCallId: String(message.tool_call_id || ""),
      toolName: String(message.name || ""),
      content: [{ type: "text", text: textContent(message.content) }],
      ...temporal
    };
  }
  return null;
}

function meaningfulMessages(messages) {
  const result = [];
  for (let inputIndex = 0; inputIndex < messages.length; inputIndex += 1) {
    const message = messages[inputIndex];
    if (!message || !["user", "assistant", "tool"].includes(message.role)) {
      continue;
    }
    const piMessage = toPiMessage(message);
    if (!piMessage) {
      continue;
    }
    result.push({
      inputIndex,
      source: message,
      piMessage,
      signature: signature(message)
    });
  }
  return result;
}

function deterministicId(sessionId, sig, occurrence) {
  return "mh-" + createHash("sha256")
    .update(sessionId + "\0" + sig + "\0" + occurrence)
    .digest("hex")
    .slice(0, 24);
}

function maybeRebaseRestoredFullSnapshot(session, incoming) {
  if (session.entries.length > 0 || session.baseOrdinal <= 0 || incoming.length === 0) {
    return;
  }
  // A fresh sidecar cannot know whether Hermes restored the complete session or
  // supplied only the post-compartment tail.  The upstream source table already
  // persists our deterministic entry id and ordinal.  If the first incoming
  // entry is the same source that MC knows at ordinal 1, this is a full restore
  // and must start at zero rather than offsetting the transcript a second time.
  const first = incoming[0];
  const firstId = deterministicId(session.id, first.signature, 1);
  const row = db.prepare(
    "SELECT message_ordinal FROM message_history_source WHERE session_id = ? AND message_id = ?"
  ).get(session.id, firstId);
  if (Number(row?.message_ordinal) === 1) {
    session.baseOrdinal = 0;
  }
}

function commonPrefixLength(existing, incoming) {
  const limit = Math.min(existing.length, incoming.length);
  let length = 0;
  while (
    length < limit &&
    existing[length].signature === incoming[length].signature
  ) {
    length += 1;
  }
  return length;
}

function tableExists(name) {
  return Boolean(
    db.prepare("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ? LIMIT 1")
      .get(name)
  );
}

function truncateMessageHistoryFrom(sessionId, floorOrdinal) {
  const floor = Math.max(1, Math.floor(floorOrdinal));
  db.transaction(() => {
    if (tableExists("message_history_fts")) {
      db.prepare(
        "DELETE FROM message_history_fts WHERE session_id = ? AND CAST(message_ordinal AS INTEGER) >= ?"
      ).run(sessionId, floor);
    }
    if (tableExists("message_fts_rowid_map")) {
      // Upstream 0.42 re-index skips a message when a rowid-map entry still
      // exists for it (isMessageAlreadyIndexed joins source with the map), so
      // a truncated range must clear the map too or the tail keeps stale bytes.
      db.prepare(
        "DELETE FROM message_fts_rowid_map WHERE session_id = ? AND message_ordinal >= ?"
      ).run(sessionId, floor);
    }
    if (tableExists("message_history_source")) {
      db.prepare(
        "DELETE FROM message_history_source WHERE session_id = ? AND message_ordinal >= ?"
      ).run(sessionId, floor);
    }
    if (tableExists("message_history_index")) {
      db.prepare(
        `UPDATE message_history_index
            SET last_indexed_ordinal = MIN(last_indexed_ordinal, ?),
                dirty_floor_ordinal = 0,
                updated_at = ?
          WHERE session_id = ?`
      ).run(floor - 1, Date.now(), sessionId);
    }
    if (tableExists("compression_depth")) {
      db.prepare(
        "DELETE FROM compression_depth WHERE session_id = ? AND message_ordinal >= ?"
      ).run(sessionId, floor);
    }
  })();
}

function deleteRemovedTagState(sessionId, removedEntries) {
  const messageIds = new Set();
  const callIds = new Set();
  for (const entry of removedEntries) {
    messageIds.add(String(entry.id || ""));
    const message = entry.message || {};
    if (message.role === "assistant" && Array.isArray(message.content)) {
      for (const part of message.content) {
        if (part?.type === "toolCall" && part.id) {
          callIds.add(String(part.id));
        }
      }
    } else if (message.role === "toolResult" && message.toolCallId) {
      callIds.add(String(message.toolCallId));
    }
  }
  messageIds.delete("");
  callIds.delete("");
  if (!tableExists("tags") || (messageIds.size === 0 && callIds.size === 0)) {
    return;
  }
  const ids = [...messageIds];
  const calls = [...callIds];
  const clauses = [];
  const params = [sessionId];
  if (ids.length > 0) {
    const q = ids.map(() => "?").join(",");
    clauses.push(`message_id IN (${q})`, `tool_owner_message_id IN (${q})`);
    params.push(...ids, ...ids);
  }
  if (calls.length > 0) {
    clauses.push(`message_id IN (${calls.map(() => "?").join(",")})`);
    params.push(...calls);
  }
  const rows = db.prepare(
    `SELECT tag_number FROM tags WHERE session_id = ? AND (${clauses.join(" OR ")})`
  ).all(...params);
  db.transaction(() => {
    for (const row of rows) {
      const tag = Number(row.tag_number);
      if (!Number.isFinite(tag)) {
        continue;
      }
      if (tableExists("source_contents")) {
        db.prepare(
          "DELETE FROM source_contents WHERE session_id = ? AND tag_id = ?"
        ).run(sessionId, tag);
      }
      if (tableExists("pending_ops")) {
        db.prepare(
          "DELETE FROM pending_ops WHERE session_id = ? AND tag_id = ?"
        ).run(sessionId, tag);
      }
      db.prepare(
        "DELETE FROM tags WHERE session_id = ? AND tag_number = ?"
      ).run(sessionId, tag);
    }
  })();
}

function resetSessionDerivedState(session) {
  // This is the host-side equivalent of upstream clearSession() for a branch
  // rewind that invalidates already-published compartments.  The list mirrors
  // MC's session-scoped tables; project-wide memories/notes/schedules are not
  // guessed or rolled back by the connector.
  const sessionTables = [
    "pending_ops",
    "source_contents",
    "tool_owner_backfill_state",
    "tags",
    "session_meta",
    "compartment_chunk_embeddings",
    "compartments",
    "compression_depth",
    "session_facts",
    "compartment_state_lease",
    "recomp_compartments",
    "recomp_facts",
    "user_memory_candidates",
    "primer_candidates",
    "m0_mutation_log",
    "compartment_events",
    "subagent_invocations",
    "historian_runs",
    "plugin_messages",
    "transform_decisions",
    "synapse_batch_ledger",
    "embedding_measurement_corpus",
    "pending_session_cleanup",
    "message_history_fts",
    "message_fts_rowid_map",
    "message_history_source",
    "message_history_index"
  ];
  db.transaction(() => {
    for (const table of sessionTables) {
      if (!tableExists(table)) {
        continue;
      }
      db.prepare(`DELETE FROM ${table} WHERE session_id = ?`).run(session.id);
    }
    if (tableExists("notes")) {
      db.prepare(
        "DELETE FROM notes WHERE session_id = ? AND type = 'session'"
      ).run(session.id);
    }
  })();
  mc("recordSessionProjectIdentity")(db, session.id, session.projectIdentity);
  session.entries = [];
  session.raw = [];
  session.baseOrdinal = 0;
  session.pendingHistorian = null;
  session.tagger = mc("createTagger")();
  session.scheduler = null;
  session.schedulerConfigKey = "";
  session.lastUsage = { percentage: 0, inputTokens: 0 };
  syncSessionPolicy(session);
}

function reconcileBranchSnapshot(session, incoming) {
  const existing = session.entries;
  if (existing.length === 0) {
    return 0;
  }
  const prefix = commonPrefixLength(existing, incoming);
  if (prefix === existing.length && incoming.length >= existing.length) {
    return prefix;
  }
  if (prefix === existing.length && incoming.length === existing.length) {
    return prefix;
  }

  rawMessagesFor(session);
  const oldOrdinals = mapEntriesToRaw(session);
  const removed = existing.slice(prefix);
  let floor = Infinity;
  for (const entry of removed) {
    const ordinal = oldOrdinals.get(entry.id);
    if (Number.isFinite(ordinal)) {
      floor = Math.min(floor, ordinal);
    }
  }
  if (!Number.isFinite(floor)) {
    floor = session.baseOrdinal + prefix + 1;
  }
  const lastCompartmentEnd = mc("getLastCompartmentEndMessage")(db, session.id);
  if (lastCompartmentEnd >= floor) {
    resetSessionDerivedState(session);
    return 0;
  }

  deleteRemovedTagState(session.id, removed);
  truncateMessageHistoryFrom(session.id, floor);
  existing.splice(prefix);
  session.raw = [];
  session.pendingHistorian = null;
  session.tagger = mc("createTagger")();
  return prefix;
}

function buildEntryRecord(session, item, id) {
  // Hermes transcripts do not guarantee a timestamp field on every message.
  // Capture first-observation time once so MC's durable source_version remains
  // useful for retrospective ordering across process restarts.
  const timestamp = normalizeTimestampMs(item.source?.timestamp) ?? Date.now();
  return {
    id,
    signature: item.signature,
    message: item.piMessage,
    timestamp,
    // Pi SessionEntry.version is the historian's source-time hint. Preserve the
    // host timestamp when Hermes has one; identity matching uses signature.
    version: timestamp ?? item.signature
  };
}

function assignEntries(session, messages) {
  const incoming = meaningfulMessages(messages);
  maybeRebaseRestoredFullSnapshot(session, incoming);
  const matchedPrefix = reconcileBranchSnapshot(session, incoming);
  const existing = session.entries;
  const assigned = [];
  const occurrenceCounts = new Map();

  for (const record of existing) {
    occurrenceCounts.set(
      record.signature,
      (occurrenceCounts.get(record.signature) || 0) + 1
    );
  }

  for (let index = 0; index < incoming.length; index += 1) {
    const item = incoming[index];
    let record;
    if (index < matchedPrefix && index < existing.length) {
      record = existing[index];
    } else {
      const occurrence = (occurrenceCounts.get(item.signature) || 0) + 1;
      occurrenceCounts.set(item.signature, occurrence);
      const id = deterministicId(session.id, item.signature, occurrence);
      record = buildEntryRecord(session, item, id);
      existing.push(record);
    }
    assigned.push({ ...item, id: record.id });
  }

  return assigned;
}

function rawMessagesFor(session) {
  const entries = session.entries.map((entry) => ({
    type: "message",
    id: entry.id,
    version: entry.version,
    ...(entry.timestamp === undefined ? {} : { timestamp: entry.timestamp }),
    message: entry.message
  }));
  const raw = mc("convertEntriesToRawMessages")(entries);
  if (session.baseOrdinal > 0) {
    for (const message of raw) {
      message.ordinal += session.baseOrdinal;
    }
  }
  session.raw = raw;
  return raw;
}

function mapEntriesToRaw(session) {
  const mapped = new Map();
  const rawIds = new Map(session.raw.map((message) => [message.id, message.ordinal]));
  let pendingTools = [];

  for (const entry of session.entries) {
    const role = entry.message.role;
    if (role === "toolResult") {
      pendingTools.push(entry.id);
      continue;
    }
    if (role === "user") {
      const ordinal = rawIds.get(entry.id);
      if (ordinal !== undefined) {
        for (const pending of pendingTools) {
          mapped.set(pending, ordinal);
        }
        mapped.set(entry.id, ordinal);
      }
      pendingTools = [];
      continue;
    }
    if (role === "assistant") {
      if (pendingTools.length > 0) {
        const ordinal = rawIds.get("synth-user-" + pendingTools[0]);
        if (ordinal !== undefined) {
          for (const pending of pendingTools) {
            mapped.set(pending, ordinal);
          }
        }
        pendingTools = [];
      }
      const ordinal = rawIds.get(entry.id);
      if (ordinal !== undefined) {
        mapped.set(entry.id, ordinal);
      }
    }
  }
  if (pendingTools.length > 0) {
    const ordinal = rawIds.get("synth-user-" + pendingTools[0]);
    if (ordinal !== undefined) {
      for (const pending of pendingTools) {
        mapped.set(pending, ordinal);
      }
    }
  }
  return mapped;
}

function providerFor(session) {
  return {
    readMessages: () => session.raw,
    readMessagePage: (afterOrdinal, limit, finalWatermark) =>
      session.raw
        .filter((message) =>
          message.ordinal > afterOrdinal && message.ordinal <= finalWatermark
        )
        .slice(0, limit),
    readMessageById: (messageId) =>
      session.entries.find((entry) => entry.id === messageId) ?? null,
    getMessageCount: () =>
      session.raw.length === 0
        ? session.baseOrdinal
        : session.raw[session.raw.length - 1].ordinal
  };
}

function ingest(session, messages, index = true) {
  const assigned = assignEntries(session, messages);
  const raw = rawMessagesFor(session);
  if (index && raw.length > 0) {
    const finalWatermark = raw[raw.length - 1].ordinal;
    mc("indexMessagesAfterOrdinal")(db, session.id, raw, 0, finalWatermark);
  }
  const entryOrdinals = mapEntriesToRaw(session);
  const inputOrdinals = new Map();
  for (const item of assigned) {
    const ordinal = entryOrdinals.get(item.id);
    if (ordinal !== undefined) {
      inputOrdinals.set(item.inputIndex, ordinal);
    }
  }
  return { assigned, raw, inputOrdinals };
}

function canonicalModelKey(provider, model) {
  const providerRef = String(provider || "").trim();
  const modelRef = String(model || "").trim();
  if (!modelRef) {
    return "";
  }
  if (modelRef.includes("/")) {
    return modelRef;
  }
  if (providerRef && providerRef !== "auto") {
    return providerRef + "/" + modelRef;
  }
  return modelRef;
}

function schedulerForSession(session) {
  const key = JSON.stringify([
    session.config.execute_threshold_percentage,
    session.config.execute_threshold_tokens ?? null
  ]);
  if (!session.scheduler || session.schedulerConfigKey !== key) {
    session.scheduler = mc("createScheduler")({
      executeThresholdPercentage: session.config.execute_threshold_percentage,
      executeThresholdTokens: session.config.execute_threshold_tokens
    });
    session.schedulerConfigKey = key;
  }
  return session.scheduler;
}

function syncSessionPolicy(session) {
  const meta = mc("getOrCreateSessionMeta")(db, session.id);
  const modelKey = session.modelKey || meta.lastObservedModelKey || "";
  const cacheTtl = resolveCacheTtl(session.config.cache_ttl, modelKey);
  const updates = { cacheTtl };
  if (modelKey) {
    updates.lastObservedModelKey = modelKey;
  }
  if (session.contextLimit > 0) {
    updates.lastUsageContextLimit = session.contextLimit;
  }
  mc("updateSessionMeta")(db, session.id, updates);
  session.modelKey = modelKey;
  session.lastUsage = {
    percentage: Number(meta.lastContextPercentage || 0),
    inputTokens: Number(meta.lastInputTokens || 0)
  };
  if (!session.contextLimit && Number(meta.lastUsageContextLimit || 0) > 0) {
    session.contextLimit = Number(meta.lastUsageContextLimit);
  }
  return mc("getOrCreateSessionMeta")(db, session.id);
}

function updateModel(args) {
  const session = getSession(args);
  session.contextLimit = Math.max(0, Number(args.context_length || 0));
  session.provider = String(args.provider || "");
  session.modelKey = canonicalModelKey(args.provider, args.model);
  const cacheTtl = resolveCacheTtl(
    session.config.cache_ttl,
    session.modelKey
  );
  mc("updateSessionMeta")(db, session.id, {
    cacheTtl,
    lastObservedModelKey: session.modelKey || null,
    lastUsageContextLimit: session.contextLimit || null
  });
  return {
    model_key: session.modelKey,
    context_limit: session.contextLimit,
    cache_ttl: cacheTtl
  };
}

function updateUsage(args) {
  const session = getSession(args);
  const inputTokens = Math.max(0, Number(args.input_tokens || 0));
  const contextLimit = Math.max(
    0,
    Number(args.context_length || session.contextLimit || 0)
  );
  if (contextLimit > 0) {
    session.contextLimit = contextLimit;
  }
  const percentage = contextLimit > 0 ? inputTokens / contextLimit * 100 : 0;
  session.lastUsage = { percentage, inputTokens };
  const meta = mc("getOrCreateSessionMeta")(db, session.id);
  const updates = {
    lastResponseTime: Date.now(),
    lastContextPercentage: percentage,
    lastInputTokens: inputTokens,
    observedSafeInputTokens: Math.max(
      Number(meta.observedSafeInputTokens || 0),
      inputTokens
    )
  };
  if (contextLimit > 0) {
    updates.lastUsageContextLimit = contextLimit;
  }
  mc("updateSessionMeta")(db, session.id, updates);
  return { percentage, input_tokens: inputTokens, context_limit: contextLimit };
}

function schedulerDecision(session) {
  if (!session.config.compaction?.enabled) {
    return "disabled";
  }
  const meta = mc("getOrCreateSessionMeta")(db, session.id);
  return schedulerForSession(session).shouldExecute(
    meta,
    session.lastUsage,
    Date.now(),
    session.id,
    session.modelKey || undefined,
    session.contextLimit || undefined
  );
}

function fromPiMessage(original, message) {
  const output = structuredClone(original);
  if (!message || typeof message !== "object") {
    return output;
  }
  if (message.role === "user") {
    output.content = textContent(message.content);
    return output;
  }
  if (message.role === "assistant") {
    const parts = Array.isArray(message.content) ? message.content : [];
    output.content = parts
      .filter((part) => part?.type === "text")
      .map((part) => String(part.text || ""))
      .join("\n");
    output.tool_calls = parts
      .filter((part) => part?.type === "toolCall")
      .map((part) => ({
        id: String(part.id || ""),
        type: "function",
        function: {
          name: String(part.name || ""),
          arguments: typeof part.arguments === "string"
            ? part.arguments
            : JSON.stringify(part.arguments || {})
        }
      }));
    return output;
  }
  if (message.role === "toolResult") {
    output.content = textContent(message.content);
  }
  return output;
}

// Upstream 0.42.x: "protected_tags" is deprecated and stripped at config load,
// so session.config.protected_tags is undefined. Protection is token-based:
// the floor is the configured protected_tokens override (>= 4000) or the
// derived default clamp(round(0.05 * usableSoft), min(16k, 8% usable), 64k),
// and the protected set is the newest tool-tag window covering that floor
// (message tags are never protected by it). Mirrors
// deriveDefaultProtectedTokens + getProtectionWindowForSession + the
// applyPendingOperations call inside upstream runPipeline.
function deriveProtectedFloor(session) {
  const override = Number(session.config.protected_tokens);
  if (Number.isInteger(override) && override >= 4000 && override <= 1_000_000) {
    return override;
  }
  const usableSoft = Number(
    session.contextLimit || session.lastUsage?.inputTokens || 200_000
  );
  const soft = usableSoft > 0 ? usableSoft : 200_000;
  const low = Math.min(16_000, Math.round(0.08 * soft));
  return Math.max(low, Math.min(64_000, Math.round(0.05 * soft)));
}

function protectedTagNumberSetForApply(session) {
  const floor = deriveProtectedFloor(session);
  const window = mc("getProtectionWindowForSession")(db, session.id, floor);
  return window.tagNumberSet.tagNumbers;
}

function applyMagicContextTransform(session, messages, options = {}) {
  const ingested = options.ingested || ingest(session, messages, true);
  if (ingested.assigned.length === 0) {
    return {
      messages: [...messages],
      ingested,
      scheduler_decision: schedulerDecision(session),
      pending_ops: 0,
      mutated: false
    };
  }
  session.tagger = session.tagger || mc("createTagger")();
  const piMessages = ingested.assigned.map((item) => structuredClone(item.piMessage));
  if (session.config.temporal_awareness === true) {
    mc("injectPiTemporalMarkers")(piMessages);
  }
  const entryIds = ingested.assigned.map((item) => item.id);
  const transcript = mc("createPiTranscript")(piMessages, session.id, entryIds);
  const tagged = mc("tagTranscript")(
    session.id,
    transcript,
    session.tagger,
    db,
    { skipPrefixInjection: options.inject_tags === false }
  );
  let mutated = Boolean(
    mc("applyFlushedStatuses")(session.id, db, tagged.targets)
  );
  const decision = schedulerDecision(session);
  let pending = mc("getPendingOps")(db, session.id);
  if (
    options.apply_pending !== false &&
    decision === "execute" &&
    pending.length > 0
  ) {
    const protectedSet = protectedTagNumberSetForApply(session);
    mutated = Boolean(
      mc("applyPendingOperations")(
        session.id,
        db,
        tagged.targets,
        protectedSet
      )
    ) || mutated;
    pending = mc("getPendingOps")(db, session.id);
  }
  transcript.commit();
  const transformed = transcript.getOutputMessages();
  const output = messages.map((message) => structuredClone(message));
  for (let index = 0; index < ingested.assigned.length; index += 1) {
    const assigned = ingested.assigned[index];
    output[assigned.inputIndex] = fromPiMessage(
      assigned.source,
      transformed[index]
    );
  }
  return {
    messages: output,
    ingested,
    scheduler_decision: decision,
    pending_ops: pending.length,
    mutated
  };
}

function pressureState(args) {
  const session = getSession(args);
  if (!session.config.compaction?.enabled) {
    return {
      enabled: false,
      should_block: false,
      percentage: 0,
      execute_threshold_percentage: 0,
      emergency_percentage: 95
    };
  }
  const historian = mc("resolveHistorianFromConfig")(session.config);
  if (!historian) {
    return {
      enabled: false,
      should_block: false,
      percentage: 0,
      execute_threshold_percentage: 0,
      emergency_percentage: 95
    };
  }
  const contextLimit = Math.max(
    0,
    Number(args.context_length || session.contextLimit || 0)
  );
  const inputTokens = Math.max(
    0,
    Number(args.input_tokens ?? session.lastUsage.inputTokens ?? 0)
  );
  const inputs = mc("resolvePiHistorianTriggerInputs")({
    historian,
    modelKey: session.modelKey || undefined,
    usageContextLimit: contextLimit || undefined,
    sessionId: session.id
  });
  const bands = mc("escalationBands")(inputs.executeThresholdPercentage);
  const percentage = contextLimit > 0 ? inputTokens / contextLimit * 100 : 0;
  return {
    enabled: true,
    should_block: percentage >= bands.emergencyPercentage,
    percentage,
    execute_threshold_percentage: inputs.executeThresholdPercentage,
    force_materialization_percentage: bands.forceMaterializationPercentage,
    emergency_percentage: bands.emergencyPercentage,
    context_limit: contextLimit,
    input_tokens: inputTokens
  };
}

function historianDecision(args) {
  const session = getSession(args);
  if (!session.config.compaction?.enabled) {
    return { should_fire: false, reason: "compaction-disabled" };
  }
  const historian = mc("resolveHistorianFromConfig")(session.config);
  if (!historian) {
    return { should_fire: false, reason: "historian-disabled" };
  }
  const messages = Array.isArray(args.messages) ? args.messages : [];
  const transformed = applyMagicContextTransform(session, messages, {
    inject_tags: false,
    apply_pending: false
  });
  const inputs = mc("resolvePiHistorianTriggerInputs")({
    historian,
    modelKey: session.modelKey || undefined,
    usageContextLimit: session.contextLimit || undefined,
    sessionId: session.id
  });
  const meta = mc("getOrCreateSessionMeta")(db, session.id);
  const trigger = mc("withRawMessageProvider")(
    session.id,
    providerFor(session),
    () => mc("checkCompartmentTrigger")(
      db,
      session.id,
      meta,
      session.lastUsage,
      0,
      inputs.executeThresholdPercentage,
      inputs.triggerBudget,
      inputs.clearReasoningAge,
      inputs.commitClusterTrigger,
      mc("getActiveTagsBySession")(db, session.id),
      inputs.contextLimit,
      undefined,
      undefined,
      undefined
    )
  );
  return {
    should_fire: Boolean(trigger?.shouldFire),
    reason: String(trigger?.reason || "not-due"),
    boundary_snapshot: trigger?.boundarySnapshot || null,
    execute_threshold_percentage: inputs.executeThresholdPercentage,
    trigger_budget: inputs.triggerBudget,
    context_limit: inputs.contextLimit,
    scheduler_decision: transformed.scheduler_decision
  };
}

function curateTaskRunnable(config) {
  const schedule = config.dreamer?.tasks?.curate?.schedule;
  return (
    typeof schedule === "string" &&
    schedule.trim().length > 0 &&
    Boolean(mc("isDreamerRunnable")(config))
  );
}

function configSummary(config) {
  const historian = mc("resolveHistorianFromConfig")(config);
  const model = String(historian?.model || "");
  return {
    enabled: Boolean(config.enabled),
    compaction_enabled: Boolean(config.compaction?.enabled),
    execute_threshold_percentage: config.execute_threshold_percentage,
    execute_threshold_tokens: config.execute_threshold_tokens ?? null,
    cache_ttl: config.cache_ttl,
    history_budget_percentage: Number(config.history_budget_percentage || 0.15),
    protected_tags: Number(config.protected_tags || 20),
    commit_cluster_trigger: config.commit_cluster_trigger ?? null,
    historian_timeout_ms: Number(historian?.timeoutMs || config.historian_timeout_ms || 120000),
    historian_model: model,
    historian_two_pass: Boolean(historian?.twoPass),
    memory_enabled: Boolean(config.memory?.enabled),
    memory_budget_tokens: Number(config.memory?.injection_budget_tokens || 4000),
    memory_auto_promote: Boolean(config.memory?.auto_promote),
    dreamer_enabled: curateTaskRunnable(config),
    dreamer_model: String(config.dreamer?.model || model)
  };
}

function dreamerToolSchemas() {
  const tools = new Map();
  const pi = {
    registerTool(tool) {
      tools.set(tool.name, tool);
    },
    registerCommand() {}
  };
  mc("registerMagicContextTools")(pi, {
    db,
    ensureProjectRegistered: async () => {},
    resolveProjectIdentity: () => "magic-hermes-dreamer-tool-template",
    memoryEnabled: true,
    embeddingEnabled: true,
    gitCommitsEnabled: true,
    memoryToolEnabled: true,
    allowDreamerActions: true,
    dreamerEnabled: true,
    todowriteEnabled: false,
    compactionOff: false
  });
  return ["ctx_memory", "ctx_search"]
    .map((name) => tools.get(name))
    .filter(Boolean)
    .map((tool) => ({
      name: tool.name,
      description: String(tool.description || ""),
      parameters: tool.parameters || { type: "object", properties: {} }
    }));
}

async function captureTools(session) {
  const tools = new Map();
  const config = session.config;
  const pi = {
    registerTool(tool) {
      tools.set(tool.name, tool);
    },
    registerCommand() {}
  };
  mc("registerMagicContextTools")(pi, {
    db,
    ensureProjectRegistered: async () =>
      mc("ensureProjectRegisteredFromPiDirectory")(session.projectRoot, db),
    resolveProjectIdentity: () => session.projectIdentity,
    memoryEnabled: Boolean(config.memory?.enabled),
    embeddingEnabled: Boolean(config.embedding?.enabled),
    gitCommitsEnabled: Boolean(config.memory?.git_commit_indexing?.enabled),
    memoryToolEnabled: true,
    allowDreamerActions: true,
    dreamerEnabled: mc("isDreamerRunnable")(config),
    todowriteEnabled: false,
    compactionOff: !Boolean(config.compaction?.enabled),
    // Without this, ctx_reduce defaults to 20 protected tags; sessions with
    // fewer than 20 active tags would defer every drop forever (the pending
    // op is queued but applyPendingOperations always skips it as protected).
    protectedTags: Number(config.protected_tags || 20),
    resolveProtectedTags: () => Number(config.protected_tags || 20)
  });

  session.tools = tools;
}

async function bind(args) {
  const sessionId = String(args.session_id || "");
  if (!sessionId) {
    throw new Error("session_id is required");
  }
  const projectRoot = resolve(String(args.project_root || process.cwd()));
  const loaded = mc("loadPiConfig")({ cwd: projectRoot });
  const config = loaded.config;
  if (!config.enabled) {
    throw new Error("Magic Context is disabled by the shared CortexKit config");
  }
  const projectIdentity = mc("resolveProjectIdentityForSession")(
    projectRoot,
    Boolean(config.allow_home_project)
  );
  if (!projectIdentity) {
    throw new Error(
      "Magic Context could not resolve a project identity for " + projectRoot
    );
  }

  let session = sessions.get(sessionId);
  if (!session) {
    const lastCompartmentEnd = mc("getLastCompartmentEndMessage")(db, sessionId);
    session = {
      id: sessionId,
      projectRoot,
      projectIdentity,
      config,
      entries: [],
      raw: [],
      baseOrdinal: Math.max(0, lastCompartmentEnd),
      tools: new Map(),
      pendingHistorian: null,
      tagger: mc("createTagger")(),
      scheduler: null,
      schedulerConfigKey: "",
      lastUsage: { percentage: 0, inputTokens: 0 },
      contextLimit: 0,
      provider: "",
      modelKey: "",
      promptSurfaceRuntime: mc("createPromptSurfaceRuntime")({
        harness: "hermes",
        directory: projectRoot,
        warn: () => {}
      }),
      configLoadedFrom: [...(loaded.loadedFromPaths || [])],
      configWarnings: [...(loaded.warnings || [])]
    };
    sessions.set(sessionId, session);
  } else {
    session.projectRoot = projectRoot;
    session.projectIdentity = projectIdentity;
    session.config = config;
    session.scheduler = null;
    session.schedulerConfigKey = "";
    session.promptSurfaceRuntime = mc("createPromptSurfaceRuntime")({
      harness: "hermes",
      directory: projectRoot,
      warn: () => {}
    });
    session.configLoadedFrom = [...(loaded.loadedFromPaths || [])];
    session.configWarnings = [...(loaded.warnings || [])];
  }

  mc("recordSessionProjectIdentity")(db, sessionId, projectIdentity);
  await mc("ensureProjectRegisteredFromPiDirectory")(projectRoot, db);
  await captureTools(session);
  syncSessionPolicy(session);

  return {
    package_version: packageJson.version,
    project_identity: projectIdentity,
    config: configSummary(config),
    config_loaded_from: [...(loaded.loadedFromPaths || [])],
    config_warnings: [...(loaded.warnings || [])],
    tool_schemas: [...session.tools.values()].map((tool) => ({
      name: tool.name,
      description: tool.description,
      parameters: tool.parameters
    }))
  };
}

function getSession(args) {
  const session = sessions.get(String(args.session_id || ""));
  if (!session) {
    throw new Error("Session is not bound; call bind first");
  }
  return session;
}

function resultText(result) {
  if (!result || !Array.isArray(result.content)) {
    return "";
  }
  return result.content
    .filter((part) => part && part.type === "text")
    .map((part) => String(part.text || ""))
    .join("\n");
}

async function executeTool(args) {
  const session = getSession(args);
  const messages = Array.isArray(args.messages) ? args.messages : [];
  if (messages.length > 0) {
    ingest(session, messages, true);
  } else {
    rawMessagesFor(session);
  }
  const tool = session.tools.get(String(args.name || ""));
  if (!tool) {
    throw new Error("Unknown Magic Context tool: " + String(args.name || ""));
  }
  const context = {
    cwd: session.projectRoot,
    sessionManager: {
      getSessionId: () => session.id,
      // ctx_expand intentionally re-reads the host branch so it can recover
      // complete toolCall/toolResult parts instead of FTS-only text.  Present
      // the normalized Hermes entries in Pi's public SessionEntry shape.
      // After a sidecar restart with no in-memory entries yet, the live
      // branch is empty — but upstream 0.49 refuses numeric ctx_expand unless
      // the branch contains the newest compartment's anchor message
      // (resolvePiOrdinalAlignment → locatePiRawOrdinals over getBranch()).
      // Serve the persisted indexed history (the same rows the FTS fallback
      // reads) as minimal message entries so the anchor resolves. Their ids
      // are the deterministic entry ids, identical to the in-memory ones.
      getBranch: () => {
        if (session.entries.length > 0) {
          return session.entries.map((entry) => ({
            type: "message",
            id: entry.id,
            version: entry.version,
            ...(entry.timestamp === undefined ? {} : { timestamp: entry.timestamp }),
            message: entry.message
          }));
        }
        if (session.baseOrdinal > 0) {
          return hermesIndexedRows(session.id).map((row) => ({
            type: "message",
            id: row.id,
            version: row.ts,
            timestamp: row.ts,
            message: { role: row.role, content: [{ type: "text", text: row.text }] }
          }));
        }
        return [];
      }
    }
  };
  let result = await mc("withRawMessageProvider")(
    session.id,
    providerFor(session),
    () => tool.execute(
      String(args.call_id || "magic-hermes"),
      args.arguments || {},
      undefined,
      () => {},
      context
    )
  );

  const expandText = resultText(result);
  const emptyExpand =
    args.name === "ctx_expand" &&
    (result?.isError || expandText.startsWith("No messages found in range"));
  if (emptyExpand) {
    const start = Number(args.arguments?.start);
    const end = Number(args.arguments?.end);
    if (Number.isFinite(start) && Number.isFinite(end)) {
      const fallback = mc("buildCanonicalChunkTextFromFts")(
        db,
        session.id,
        start,
        end
      );
      if (fallback) {
        result = { content: [{ type: "text", text: fallback }] };
      }
    }
  }
  return {
    text: resultText(result),
    is_error: Boolean(result?.isError),
    result
  };
}

function applyMagicContextGuidance(session, messages, isCacheBusting = false) {
  const output = messages.map((message) => structuredClone(message));
  const injectionConfig = session.config.system_prompt_injection;
  if (injectionConfig?.enabled === false) {
    return output;
  }

  let systemIndex = output.findIndex((message) => message?.role === "system");
  if (systemIndex < 0) {
    // Hermes supplies the real system prompt on host requests. Runtime-only
    // probes may omit it; do not synthesize one here because stable message
    // indices are based on the host request shape.
    return output;
  }
  const existingSystemPrompt = textContent(output[systemIndex]?.content);
  const skipSignatures = injectionConfig?.skip_signatures || [];
  if (
    skipSignatures.some(
      (signature) =>
        typeof signature === "string" &&
        signature.length > 0 &&
        existingSystemPrompt.includes(signature)
    )
  ) {
    return output;
  }

  const surface = session.promptSurfaceRuntime.resolveGuidance(
    session.config.prompt_surface,
    session.modelKey || undefined
  );
  const block = mc("buildMagicContextBlock")({
    db,
    cwd: session.projectRoot,
    sessionId: session.id,
    memoryEnabled: session.config.memory?.enabled !== false,
    includeGuidance: true,
    protectedTags: session.config.protected_tags,
    ctxReduceCallable: Boolean(session.config.compaction?.enabled),
    dreamerEnabled: mc("isDreamerRunnable")(session.config),
    temporalAwarenessEnabled: session.config.temporal_awareness === true,
    cavemanTextCompressionEnabled:
      session.config.caveman_text_compression?.enabled === true,
    language: session.config.language,
    promptSurfacePreset: surface.preset,
    primaryGuidanceOverride: surface.primaryOverride,
    userMemoriesEnabled: mc("userMemoryCollectionEnabled")(session.config.dreamer),
    isCacheBusting,
    existingSystemPrompt
  });
  if (!block) {
    return output;
  }

  const composed = mc("composeMagicContextSystemPrompt")(existingSystemPrompt, block);
  const processed = mc("processSystemPromptForCache")({
    db,
    sessionId: session.id,
    systemPrompt: composed,
    isCacheBusting,
    promptSurfacePreset: surface.preset
  });
  if (systemIndex >= 0) {
    output[systemIndex] = {
      ...output[systemIndex],
      content: processed.systemPrompt
    };
  } else {
    systemIndex = 0;
    output.unshift({ role: "system", content: processed.systemPrompt });
  }
  return output;
}

function requestSystemHash(messages) {
  const systemText = messages
    .filter((message) => ["system", "developer"].includes(String(message?.role || "")))
    .map((message) => textContent(message?.content))
    .join("\n\0\n");
  return systemText
    ? createHash("sha256").update(systemText).digest("hex")
    : "";
}

function piContentToHermes(content) {
  if (typeof content === "string") {
    return content;
  }
  if (!Array.isArray(content)) {
    return textContent(content);
  }
  const parts = [];
  for (const part of content) {
    if (!part || typeof part !== "object") {
      continue;
    }
    if (part.type === "text") {
      parts.push({ type: "text", text: String(part.text || "") });
    } else if (part.type === "image" && part.mimeType && part.data) {
      parts.push({
        type: "image_url",
        image_url: { url: `data:${part.mimeType};base64,${part.data}` }
      });
    }
  }
  if (parts.length === 1 && parts[0].type === "text") {
    return parts[0].text;
  }
  return parts;
}

function m0M1State(
  session,
  messages,
  historyBudgetTokens,
  { compactionOff = false } = {}
) {
  const meta = mc("getOrCreateSessionMeta")(db, session.id);
  let cacheExpired = false;
  try {
    const ttlMs = mc("parseCacheTtl")(meta.cacheTtl);
    cacheExpired = mc("isPiHardCacheExpired")(
      Number(meta.lastResponseTime || 0),
      ttlMs,
      Date.now()
    );
  } catch {
    cacheExpired = false;
  }
  return {
    sessionId: session.id,
    projectIdentity: session.projectIdentity,
    projectDirectory: session.projectRoot,
    memoryEnabled: session.config.memory?.enabled !== false,
    injectDocs: session.config.dreamer?.inject_docs !== false,
    injectionBudgetTokens: Number(
      session.config.memory?.injection_budget_tokens || 4000
    ),
    historyBudgetTokens: Math.max(1, Number(historyBudgetTokens || 16000)),
    muralEnabled: session.config.mural?.enabled === true,
    compactionOff,
    hardSignals: {
      systemHash: requestSystemHash(messages),
      modelKey: session.modelKey || "",
      cacheExpired,
      lastResponseTime: Number(meta.lastResponseTime || 0)
    }
  };
}

async function renderUpstreamPiContext(
  session,
  transformed,
  historyBudgetTokens,
  { compactionOff = false, applyNudges = true, applyAutoSearch = true } = {}
) {
  const piMessages = [];
  const entryIds = [];
  const entryIdByRef = new Map();
  const originalByRef = new Map();
  for (const assigned of transformed.ingested.assigned) {
    const original = transformed.messages[assigned.inputIndex];
    const piMessage = toPiMessage(original);
    if (!piMessage) {
      continue;
    }
    piMessages.push(piMessage);
    entryIds.push(assigned.id);
    entryIdByRef.set(piMessage, assigned.id);
    originalByRef.set(piMessage, original);
  }

  const injection = mc("injectM0M1Pi")(
    m0M1State(session, transformed.messages, historyBudgetTokens, { compactionOff }),
    db,
    piMessages,
    entryIds,
    transformed.mutated
  );

  // Upstream runs sticky note nudges after the core transform/injection and
  // before auto-search. Use object identity to keep real entry ids aligned even
  // after m[0]/m[1] synthetic messages are prepended.
  if (applyNudges) {
    mc("applyNoteNudges")({
      sessionId: session.id,
      db,
      messages: piMessages,
      projectIdentity: session.projectIdentity,
      entryIds,
      entryIdByRef,
      isCacheBusting: transformed.mutated || injection.m0Materialized === true,
      syntheticLeadingCount: Number(injection.syntheticLeadingCount || 0)
    });
  }

  const autoOptions = mc("resolveAutoSearchFromConfig")(session.config);
  if (applyAutoSearch && autoOptions.enabled) {
    await mc("runAutoSearchHintForPi")({
      sessionId: session.id,
      db,
      messages: piMessages,
      entryIds,
      entryIdByRef,
      options: {
        ...autoOptions,
        projectPath: session.projectIdentity
      },
      ensureProjectRegistered: async () =>
        mc("ensureProjectRegisteredFromPiDirectory")(session.projectRoot, db)
    });
  }

  const prefix = [];
  for (const message of transformed.messages) {
    if (!["system", "developer"].includes(String(message?.role || ""))) {
      break;
    }
    prefix.push(structuredClone(message));
  }
  const rendered = [...prefix];
  for (const piMessage of piMessages) {
    const original = originalByRef.get(piMessage);
    if (original) {
      rendered.push(fromPiMessage(original, piMessage));
      continue;
    }
    if (piMessage?.role === "user") {
      rendered.push({
        role: "user",
        content: piContentToHermes(piMessage.content)
      });
    }
  }
  return { messages: rendered, injection };
}

function observe(args) {
  const session = getSession(args);
  const messages = Array.isArray(args.messages) ? args.messages : [];
  const ingested = ingest(session, messages, true);
  return {
    entry_count: session.entries.length,
    raw_message_count: ingested.raw.length,
    last_indexed_ordinal: mc("getLastIndexedOrdinal")(db, session.id)
  };
}

async function maintenanceRun(args) {
  const session = getSession(args);
  await mc("ensureProjectRegisteredFromPiDirectory")(session.projectRoot, db);

  const snapshot = mc("getProjectEmbeddingSnapshot")(session.projectIdentity);
  let memoryEmbeddings = 0;
  if (snapshot?.enabled) {
    memoryEmbeddings = Number(
      (await mc("embedUnembeddedMemoriesForProject")(
        db,
        session.projectIdentity
      )) || 0
    );
  }

  // 0.45.x synthesizes this legacy name from the async drain* replacement;
  // awaiting the 0.44.x sync sweep's plain object is a no-op.
  const stale = await mc("sweepStaleEmbeddingIdentitiesForProject")(
    db,
    session.projectIdentity
  );

  let gitSweep = false;
  const gitConfig = session.config.memory?.git_commit_indexing;
  if (gitConfig?.enabled) {
    await mc("sweepGitCommits")({
      directory: session.projectRoot,
      projectIdentity: session.projectIdentity,
      db,
      gitCommitIndexing: gitConfig
    });
    gitSweep = true;
  }

  let smartNotes = null;
  if (mc("isDreamerRunnable")(session.config)) {
    const leaseKey = mc("leaseKeyFor")(
      "evaluate-smart-notes",
      session.projectIdentity
    );
    const holderId = randomUUID();
    if (mc("acquireLease")(db, holderId, leaseKey)) {
      try {
        smartNotes = await mc("runDueCompiledSmartNoteChecks")({
          db,
          projectIdentity: session.projectIdentity,
          projectRoot: session.projectRoot,
          retinaHandoff: session.config.smart_notes?.retina_handoff === true
        });
      } finally {
        mc("releaseLease")(db, holderId, leaseKey);
      }
    }
  }

  let embeddingDrain = false;
  let embeddingLevel = "disabled";
  if (session.config.memory?.enabled !== false) {
    const coverage = mc("getEmbeddingCoverageStatus")(
      db,
      session.projectIdentity,
      session.id
    );
    if (coverage?.enabled) {
      const result = await mc("runEmbedDrain")(
        db,
        session.projectIdentity,
        session.id
      );
      embeddingDrain = true;
      embeddingLevel = String(result?.level || "unknown");
    }
  }

  return {
    memory_embeddings: memoryEmbeddings,
    stale_embedding_rows_deleted:
      Number(stale?.memoryRowsDeleted || 0) +
      Number(stale?.commitRowsDeleted || 0) +
      Number(stale?.chunkRowsDeleted || 0),
    git_sweep: gitSweep,
    smart_notes: smartNotes,
    embedding_drain: embeddingDrain,
    embedding_level: embeddingLevel
  };
}

async function renderContext(args) {
  const session = getSession(args);
  const messages = Array.isArray(args.messages) ? args.messages : [];

  // Upstream compaction-off mode keeps the knowledge layer active while
  // relinquishing all MC context-window mutation. In particular: no tags,
  // reductions, temporal/context-management markers, auto-search augmentation,
  // historian work, or synthetic reclaim state. Raw indexing still proceeds.
  if (!session.config.compaction?.enabled) {
    const ingested = ingest(session, messages, true);
    const passthrough = {
      messages: applyMagicContextGuidance(session, messages, false),
      ingested,
      mutated: false
    };
    const rendered = await renderUpstreamPiContext(
      session,
      passthrough,
      Number(args.history_budget_tokens || 0),
      {
        compactionOff: true,
        applyNudges: false,
        applyAutoSearch: false
      }
    );
    return {
      messages: rendered.messages,
      history: "",
      last_compartment_end: mc("getLastCompartmentEndMessage")(db, session.id),
      scheduler_decision: "disabled",
      pending_ops: mc("getPendingOps")(db, session.id).length,
      transformed: rendered.injection.injected === true,
      raw_message_count: ingested.raw.length,
      m0_materialized: rendered.injection.m0Materialized === true,
      m0_reason: rendered.injection.m0Reason ?? null,
      synthetic_leading_count: Number(rendered.injection.syntheticLeadingCount || 0)
    };
  }

  // Assign stable IDs first, but do not index the live user message before
  // auto-search. Otherwise the current prompt can retrieve itself as a
  // "related" message. Prior transcript rows are indexed through the ordinal
  // immediately before the latest user message, then the full raw snapshot is
  // indexed after the request-only hint has been decided.
  const ingested = ingest(session, messages, false);
  let latestUserOrdinal = 0;
  for (const assigned of ingested.assigned) {
    if (assigned.source?.role !== "user") {
      continue;
    }
    const ordinal = ingested.inputOrdinals.get(assigned.inputIndex);
    if (ordinal !== undefined) {
      latestUserOrdinal = Math.max(latestUserOrdinal, ordinal);
    }
  }
  if (latestUserOrdinal > 1 && ingested.raw.length > 0) {
    mc("indexMessagesAfterOrdinal")(
      db,
      session.id,
      ingested.raw,
      0,
      latestUserOrdinal - 1
    );
  }

  const transformed = applyMagicContextTransform(session, messages, {
    ingested,
    inject_tags: true,
    apply_pending: true
  });
  transformed.messages = applyMagicContextGuidance(
    session,
    transformed.messages,
    transformed.mutated || transformed.scheduler_decision === "execute"
  );
  const rendered = await renderUpstreamPiContext(
    session,
    transformed,
    Number(args.history_budget_tokens || 0)
  );
  if (ingested.raw.length > 0) {
    mc("indexMessagesAfterOrdinal")(
      db,
      session.id,
      ingested.raw,
      0,
      ingested.raw[ingested.raw.length - 1].ordinal
    );
  }
  return {
    messages: rendered.messages,
    history: "",
    last_compartment_end: mc("getLastCompartmentEndMessage")(db, session.id),
    scheduler_decision: transformed.scheduler_decision,
    pending_ops: transformed.pending_ops,
    transformed: true,
    m0_materialized: rendered.injection.m0Materialized === true,
    m0_reason: rendered.injection.m0Reason ?? null,
    synthetic_leading_count: Number(rendered.injection.syntheticLeadingCount || 0)
  };
}

// Hermes-lane historian telemetry: upstream's own writer records exactly one
// row per terminal outcome of an engaged pass into the shared historian_runs
// table, giving the Hermes lane the same observability the pi and opencode
// lanes already have. Recording is a fail-open side channel — it must never
// block or break compaction (upstream's writer swallows its own errors; this
// wrapper keeps that guarantee for symbol or input-shape drift).
function recordHistorianRunOutcome(session, fields) {
  try {
    mc("recordHistorianRun")(db, {
      sessionId: session.id,
      harness: "hermes",
      runKind: "incremental",
      ...fields
    });
  } catch {
    // Best-effort telemetry only; historian behavior is unchanged.
  }
}

function historianPrepare(args) {
  const session = getSession(args);
  const messages = Array.isArray(args.messages) ? args.messages : [];
  const ingested = ingest(session, messages, true);
  const priorCompartments = mc("getCompartments")(db, session.id);
  const lastEnd = mc("getLastCompartmentEndMessage")(db, session.id);
  const boundary = args.boundary_snapshot && typeof args.boundary_snapshot === "object"
    ? args.boundary_snapshot
    : null;
  const offset = Math.max(
    1,
    lastEnd + 1,
    Number(boundary?.offset || 0)
  );
  const rawEnd = ingested.raw.length > 0
    ? ingested.raw[ingested.raw.length - 1].ordinal
    : session.baseOrdinal;
  const protectLast = Math.max(0, Number(args.protect_last_n ?? 6));
  const protectedTailStart = boundary && Number(boundary.eligibleEndOrdinal || 0) > 0
    ? Number(boundary.eligibleEndOrdinal)
    : Math.max(offset, rawEnd - protectLast + 1);
  if (protectedTailStart <= offset) {
    session.pendingHistorian = null;
    recordHistorianRunOutcome(session, {
      status: "noop",
      failureReason: "protected-tail"
    });
    return { ready: false, reason: "protected-tail" };
  }

  const historian = mc("resolveHistorianFromConfig")(session.config);
  if (!historian) {
    recordHistorianRunOutcome(session, {
      status: "noop",
      failureReason: "historian-disabled"
    });
    return { ready: false, reason: "historian-disabled" };
  }
  const model = String(historian.model || "");
  const contextLimit = mc("resolveHistorianContextLimit")(model);
  const chunkTokens = mc("deriveHistorianChunkTokens")(contextLimit);
  const chunk = mc("withRawMessageProvider")(
    session.id,
    providerFor(session),
    () => mc("readSessionChunk")(
      session.id,
      chunkTokens,
      offset,
      protectedTailStart
    )
  );
  if (!chunk.text || chunk.messageCount === 0) {
    session.pendingHistorian = null;
    recordHistorianRunOutcome(session, {
      status: "noop",
      failureReason: "empty-chunk"
    });
    return { ready: false, reason: "empty-chunk" };
  }

  const memories = mc("getMemoriesByProject")(
    db,
    session.projectIdentity,
    ["active", "permanent"]
  );
  const selected = mc("trimMemoriesToBudgetV2")(
    session.id,
    memories,
    Number(session.config.memory?.injection_budget_tokens || 4000)
  ).renderOrder;
  const projectMemory = mc("renderMemoryBlockV2")(selected);
  const references = mc("buildReferenceBlocks")({
    sessionId: session.id,
    chunkStart: chunk.startIndex,
    sessionCompartments: priorCompartments
  });
  const prompt = mc("buildCompartmentAgentPrompt")({
    seedExamples: references.seedExamples,
    sessionReferences: references.sessionReferences,
    projectMemory,
    inputSource: chunk.text,
    memoryEnabled: Boolean(session.config.memory?.enabled)
  });
  const systemPrompt = mc("withContentLanguageDirective")(
    mc("COMPARTMENT_AGENT_SYSTEM_PROMPT"),
    session.config.language,
    { preserveUserQuotes: true }
  );
  const editorSystemPrompt = mc("withContentLanguageDirective")(
    mc("HISTORIAN_EDITOR_SYSTEM_PROMPT"),
    session.config.language,
    { preserveUserQuotes: true }
  );

  const leaseHolder = String(
    args.holder_id || `magic-hermes:${process.pid}:${session.id}`
  );
  const lease = mc("acquireCompartmentLease")(db, session.id, leaseHolder);
  if (!lease) {
    session.pendingHistorian = null;
    recordHistorianRunOutcome(session, {
      status: "noop",
      failureReason: "lease-held"
    });
    return { ready: false, reason: "lease-held" };
  }
  mc("updateSessionMeta")(db, session.id, { compartmentInProgress: true });
  session.pendingHistorian = {
    chunk,
    priorCompartments,
    inputMessages: messages,
    inputOrdinals: ingested.inputOrdinals,
    historyBudgetTokens: Number(args.history_budget_tokens || 0),
    prompt,
    systemPrompt,
    editorSystemPrompt,
    validatedDraft: null,
    leaseHolder,
    boundary
  };
  return {
    ready: true,
    system_prompt: systemPrompt,
    prompt,
    chunk: {
      start: chunk.startIndex,
      end: chunk.endIndex,
      message_count: chunk.messageCount,
      token_estimate: chunk.tokenEstimate
    },
    model,
    two_pass: Boolean(historian.twoPass),
    timeout_ms: Number(historian.timeoutMs || 120000),
    boundary_snapshot: boundary
  };
}

function historianRenew(args) {
  const session = getSession(args);
  const pending = session.pendingHistorian;
  if (!pending?.leaseHolder) {
    return { renewed: false, reason: "no-pending-historian" };
  }
  return {
    renewed: Boolean(
      mc("renewCompartmentLease")(db, session.id, pending.leaseHolder)
    )
  };
}

// R6/U16b (run 589cf794): upstream getCompartments materializes every
// compartment row for the session (`SELECT * ... ORDER BY sequence ASC`)
// only for the caller to immediately discard all but the newest N ids.
// Inside the publish transaction that full fetch is the historian's own
// unbounded read against the shared store. The bounded mirror below
// reads exactly N ids using the same table and ordering, and falls back
// to the original full fetch on any error so upstream schema drift can
// degrade the optimization, never the publication.
function lastCompartmentIds(db, sessionId, count) {
  if (!(count > 0)) {
    return [];
  }
  try {
    const rows = db
      .prepare(
        "SELECT id FROM compartments WHERE session_id = ? " +
          "ORDER BY sequence DESC LIMIT ?"
      )
      .all(sessionId, count);
    return rows.map((row) => row.id).reverse();
  } catch {
    return mc("getCompartments")(db, sessionId)
      .slice(-count)
      .map((compartment) => compartment.id);
  }
}

// Upstream contract string (KTD2/KTD5): @cortexkit/pi-magic-context mints this
// exact rejection in validateParsedCompartments (dist/index.js — "output left
// uncovered messages ${expectedStart}-${chunkEnd} without <unprocessed_from>")
// when the historian covered a contiguous prefix but omitted the trailing
// <unprocessed_from> suffix declaration. Anchored at both ends so ONLY this
// class matches; if a future upstream series rewords the string, the match
// fails and behavior degrades silently to today's repair/reject path — the
// salvage regression test is the drift tripwire that goes red.
const UNCOVERED_SUFFIX_ERROR_RE =
  /^Historian returned invalid compartment output: output left uncovered messages (\d+)-(\d+) without <unprocessed_from>$/;

async function historianPublish(args) {
  const session = getSession(args);
  const pending = session.pendingHistorian;
  if (!pending) {
    throw new Error("No historian pass is pending");
  }
  const output = String(args.output || "");
  // The text this pass publishes onward (two-pass editor prompt). It starts
  // as the received output and becomes the marker-appended text only when the
  // uncovered-suffix salvage below re-validates cleanly.
  let publishText = output;
  let validation = mc("validateHistorianOutput")(
    output,
    session.id,
    pending.chunk,
    pending.priorCompartments,
    pending.priorCompartments.length
  );
  // Uncovered-suffix salvage (maestro A4 d59758598379): a rejection that is
  // SOLELY the missing <unprocessed_from> declaration over an otherwise
  // accepted contiguous prefix is completed deterministically by appending
  // the marker with the ordinal the validator's own error names, then
  // re-validated through the same live validator. The validator stays
  // authoritative (R2): if the amended text does not pass, or the error is
  // any other class, behavior is byte-for-byte today's — the failure payload
  // below is built from the ORIGINAL error and text.
  if (!validation.ok) {
    const uncovered = UNCOVERED_SUFFIX_ERROR_RE.exec(
      String(validation.error || "")
    );
    if (uncovered) {
      const amended =
        `${output}\n<unprocessed_from>${uncovered[1]}</unprocessed_from>`;
      const revalidated = mc("validateHistorianOutput")(
        amended,
        session.id,
        pending.chunk,
        pending.priorCompartments,
        pending.priorCompartments.length
      );
      if (revalidated.ok) {
        validation = revalidated;
        publishText = amended;
      }
    }
  }
  const editorPass = args.editor_pass === true;
  if (editorPass && !validation.ok && pending.validatedDraft?.ok) {
    validation = pending.validatedDraft;
  } else if (!validation.ok) {
    return {
      ok: false,
      error: String(validation.error || "invalid historian output"),
      repair_prompt: mc("buildHistorianRepairPrompt")(
        pending.prompt,
        output,
        String(validation.error || "invalid historian output"),
        session.config.language
      ),
      system_prompt: pending.systemPrompt
    };
  }

  if (session.config.historian?.two_pass && !editorPass) {
    pending.validatedDraft = validation;
    return {
      ok: false,
      needs_editor: true,
      editor_system_prompt: pending.editorSystemPrompt,
      editor_prompt: mc("buildHistorianEditorPrompt")(publishText)
    };
  }

  const compartments = validation.compartments;
  const publishableEvents = (validation.events || []).filter((event) =>
    typeof event.atCompartment !== "number" ||
    event.atCompartment <= compartments.length
  );
  let promoted = [];
  let persistedIds = [];
  let eventsStored = 0;
  let published = false;
  const lastNewEnd = compartments.reduce(
    (maximum, compartment) => Math.max(maximum, Number(compartment.endMessage || 0)),
    0
  );
  db.exec("BEGIN IMMEDIATE");
  try {
    mc("appendCompartments")(db, session.id, compartments);
    persistedIds = lastCompartmentIds(db, session.id, compartments.length);
    if (session.config.memory?.enabled && session.config.memory?.auto_promote) {
      promoted = mc("promoteSessionFactsDurable")(
        db,
        session.id,
        session.projectIdentity,
        validation.facts || []
      );
    }
    if (publishableEvents.length > 0) {
      try {
        mc("insertCompartmentEvents")(
          db,
          session.id,
          publishableEvents,
          persistedIds
        );
        eventsStored = publishableEvents.length;
      } catch {
        // Event storage is an optional historian side channel upstream as well.
      }
    }
    if (lastNewEnd > 0) {
      mc("queueDropsForCompartmentalizedMessages")(db, session.id, lastNewEnd);
      mc("recordProtectedTailPublicationFloor")(db, session.id, lastNewEnd + 1);
    }
    db.exec("COMMIT");
    published = true;
  } finally {
    if (!published) {
      try {
        db.exec("ROLLBACK");
      } catch {
        // Preserve the original publication error.
      }
    }
  }

  // Record the success row while the pending pass still exists and before
  // any post-publication side effect can throw: a later rendering or
  // embedding exception reaches the engine's abort path, and
  // telemetryRecorded keeps that abort from minting a second row for this
  // pass (exactly one terminal row per engaged pass).
  pending.telemetryRecorded = true;
  {
    const telemetryIds = persistedIds.filter((id) => typeof id === "number");
    const telemetryFacts = validation.facts || [];
    const telemetryTally = {};
    for (const fact of telemetryFacts) {
      const category = String(fact.category ?? "UNKNOWN").trim() || "UNKNOWN";
      telemetryTally[category] = (telemetryTally[category] ?? 0) + 1;
    }
    const importanceValues = compartments
      .map((compartment) => compartment.importance ?? 50)
      .filter((value) => typeof value === "number" && Number.isFinite(value));
    recordHistorianRunOutcome(session, {
      status: "success",
      failureReason: null,
      chunkStartOrdinal: pending.chunk.startIndex,
      chunkEndOrdinal: pending.chunk.endIndex,
      unprocessedFrom: lastNewEnd + 1,
      compartmentsProduced: compartments.length,
      compartmentIdMin:
        telemetryIds.length > 0 ? Math.min(...telemetryIds) : null,
      compartmentIdMax:
        telemetryIds.length > 0 ? Math.max(...telemetryIds) : null,
      factsEmitted: telemetryFacts.length,
      factsByCategory: telemetryTally,
      factsPromoted: promoted.length,
      eventsEmitted: (validation.events || []).length,
      eventsPublished: eventsStored,
      importanceMin:
        importanceValues.length > 0 ? Math.min(...importanceValues) : null,
      importanceMax:
        importanceValues.length > 0 ? Math.max(...importanceValues) : null,
      importanceAvg: importanceValues.length > 0
        ? importanceValues.reduce((total, value) => total + value, 0) /
          importanceValues.length
        : null
    });
  }

  // Match the upstream post-publication side effects that feed note nudges and
  // downstream primer/embedding pipelines. These are MC-owned state changes,
  // not Hermes scheduling policy.
  mc("onNoteTrigger")(db, session.id, "historian_complete");

  let primerCandidatesStored = 0;
  if (validation.primerCandidates?.length && session.projectIdentity) {
    try {
      const candidate = validation.primerCandidates[0];
      const originIndex = Number(candidate.originCompartmentIndex || 0);
      const origin =
        originIndex >= 1 && originIndex <= compartments.length
          ? compartments[originIndex - 1]
          : null;
      const startCompartment = origin ?? compartments[0];
      const endCompartment = origin ?? compartments.at(-1);
      const sourceStartMessageId =
        startCompartment?.startMessageId ||
        `ordinal:${startCompartment?.startMessage ?? pending.chunk.startIndex}`;
      const sourceEndMessageId =
        endCompartment?.endMessageId ||
        `ordinal:${endCompartment?.endMessage ?? lastNewEnd}`;
      const sourceMessage = providerFor(session).readMessageById(sourceStartMessageId);
      const sourceMessageTime =
        mc("parseSourceMessageTime")(sourceMessage?.version) ?? Date.now();
      const stored = mc("insertPrimerCandidates")(db, [
        {
          projectPath: session.projectIdentity,
          harness: "hermes",
          sessionId: session.id,
          question: candidate.question,
          sourceCompartmentStart: startCompartment?.startMessage,
          sourceCompartmentEnd: endCompartment?.endMessage,
          sourceStartMessageId,
          sourceEndMessageId,
          sourceMessageTime
        }
      ]);
      primerCandidatesStored = Array.isArray(stored) ? stored.length : 0;
    } catch {
      // Upstream treats primer candidate capture as a non-blocking side channel.
    }
  }

  let userCandidatesStored = 0;
  if (
    mc("userMemoryCollectionEnabled")(session.config.dreamer) &&
    validation.userObservations?.length
  ) {
    try {
      mc("insertUserMemoryCandidates")(
        db,
        validation.userObservations.map((observation) => ({
          content: observation,
          sessionId: session.id,
          sourceCompartmentStart: compartments[0]?.startMessage,
          sourceCompartmentEnd: compartments.at(-1)?.endMessage
        }))
      );
      userCandidatesStored = validation.userObservations.length;
    } catch {
      // Collection is experimental upstream and must not block compaction.
    }
  }

  let embeddingsUpdated = false;
  try {
    await mc("ensureProjectRegisteredFromPiDirectory")(session.projectRoot, db);
    const snapshot = mc("getProjectEmbeddingSnapshot")(session.projectIdentity);
    if (snapshot?.enabled) {
      await mc("embedPromotedFacts")(db, session.id, session.projectIdentity, promoted);
      const chunksToEmbed = compartments
        .map((compartment, index) => ({
          id: persistedIds[index],
          startMessage: compartment.startMessage,
          endMessage: compartment.endMessage,
          sourceChunkText: pending.chunk.text
        }))
        .filter((chunk) => typeof chunk.id === "number");
      await mc("embedAndStoreCompartmentChunks")(
        db,
        session.id,
        session.projectIdentity,
        chunksToEmbed
      );
      embeddingsUpdated = true;
    }
  } catch {
    // Upstream embedding dispatch is non-blocking with respect to historian
    // publication. The compartment itself remains authoritative on failure.
  }

  mc("updateSessionMeta")(db, session.id, { compartmentInProgress: false });
  if (pending.leaseHolder) {
    mc("releaseCompartmentLease")(db, session.id, pending.leaseHolder);
  }
  const inputMessages = pending.inputMessages;
  const historyBudgetTokens = pending.historyBudgetTokens;
  session.pendingHistorian = null;

  // Materialize the post-publication request through the same authoritative
  // upstream renderer used by every normal Hermes turn. This applies queued
  // drops/cache policy and m[0]/m[1] consistently; do not keep a second
  // hand-written <session-history> rendering seam for synchronous /compress.
  const rendered = await renderContext({
    session_id: session.id,
    messages: inputMessages,
    history_budget_tokens: historyBudgetTokens
  });
  return {
    ok: true,
    compartments_added: compartments.length,
    memories_promoted: promoted.length,
    events_stored: eventsStored,
    user_memory_candidates_stored: userCandidatesStored,
    primer_candidates_stored: primerCandidatesStored,
    embeddings_updated: embeddingsUpdated,
    messages: rendered.messages,
    history: rendered.history,
    last_compartment_end: rendered.last_compartment_end
  };
}

function historianAbort(args) {
  const session = getSession(args);
  const pending = session.pendingHistorian;
  mc("updateSessionMeta")(db, session.id, { compartmentInProgress: false });
  if (pending?.leaseHolder) {
    mc("releaseCompartmentLease")(db, session.id, pending.leaseHolder);
  }
  session.pendingHistorian = null;
  // One terminal telemetry row per engaged pass: record only when a pending
  // pass existed at entry and publish has not already recorded its outcome.
  // The engine classifies engine-side failures into args.outcome; sanitize
  // defensively so the Hermes lane can never store a failed row without a
  // non-NULL failure reason.
  if (pending && !pending.telemetryRecorded) {
    const outcome = args.outcome && typeof args.outcome === "object"
      ? args.outcome
      : {};
    let status = String(outcome.status ?? "noop");
    if (status !== "success" && status !== "noop" && status !== "failed") {
      status = "noop";
    }
    let reason = outcome.reason == null ? null : String(outcome.reason);
    if (status === "failed") {
      reason = reason && reason.trim() ? reason : "unspecified failure";
    } else if (status === "noop") {
      reason = reason && reason.trim() ? reason : "aborted";
    }
    recordHistorianRunOutcome(session, {
      status,
      failureReason: reason,
      chunkStartOrdinal: pending.chunk?.startIndex ?? null,
      chunkEndOrdinal: pending.chunk?.endIndex ?? null
    });
  }
  return { aborted: true };
}

function memoryContext(args) {
  const session = getSession(args);
  const memories = mc("getMemoriesByProject")(
    db,
    session.projectIdentity,
    ["active", "permanent"]
  );
  const budget = Number(
    args.budget_tokens || session.config.memory?.injection_budget_tokens || 4000
  );
  const selected = mc("trimMemoriesToBudgetV2")(
    session.id,
    memories,
    budget
  ).renderOrder;
  return {
    text: mc("renderMemoryBlockV2")(selected),
    count: selected.length
  };
}

function parseHermesSourceTime(sourceVersion, updatedAt) {
  let value = sourceVersion;
  if (typeof value === "string") {
    const typed = value.match(/^(?:number|string):(.*)$/s);
    if (typed) {
      value = typed[1];
    }
  }
  return mc("parseSourceMessageTime")(value) ?? Number(updatedAt || 0);
}

function hermesIndexedRows(sessionId) {
  const rows = db.prepare(`
    SELECT s.session_id, s.message_id, s.message_ordinal, s.source_version,
           s.role, s.updated_at, f.content
      FROM message_history_source s
      JOIN message_history_fts f
        ON f.session_id = s.session_id AND f.message_id = s.message_id
     WHERE s.session_id = ? AND s.harness = 'hermes'
     ORDER BY s.message_ordinal ASC, s.message_id ASC
  `).all(sessionId);
  const mapped = rows.map((row) => ({
    sessionId: String(row.session_id),
    id: String(row.message_id),
    ordinal: Number(row.message_ordinal),
    role: String(row.role),
    text: String(row.content || ""),
    content: String(row.content || ""),
    ts: parseHermesSourceTime(row.source_version, row.updated_at)
  }));
  // Upstream 0.49.13+ retrospective contract: a user line is only an
  // eligible candidate when the session already saw a user message and an
  // assistant reply before it (their Pi reader passes
  // `sawUserMessage && sawAssistantReply` into normalizePiUserEntry, and
  // runRetrospectiveTask filters on followsAssistantReply === true —
  // otherwise every run no-ops with "no reply-following user lines").
  // Mirror that flag here so the Hermes provider satisfies the same gate.
  let sawUserMessage = false;
  let sawAssistantReply = false;
  for (const row of mapped) {
    if (row.role === "user") {
      if (sawUserMessage && sawAssistantReply) {
        row.followsAssistantReply = true;
      }
      sawUserMessage = true;
    } else if (sawUserMessage && row.role === "assistant") {
      sawAssistantReply = true;
    }
  }
  return mapped;
}

function createHermesRetrospectiveProvider(projectIdentity) {
  return {
    async listProjectSessions() {
      return db.prepare(`
        SELECT session_id, updated_at
          FROM session_projects
         WHERE project_path = ? AND harness = 'hermes'
         ORDER BY updated_at ASC, session_id ASC
      `).all(projectIdentity).map((row) => ({
        sessionId: String(row.session_id),
        updatedAt: Number(row.updated_at || 0)
      }));
    },
    async readUserMessagesSince(sessionId, sinceMs, capPerSession) {
      const eligible = hermesIndexedRows(sessionId)
        .filter((row) => row.role === "user" && row.ts > sinceMs)
        .sort((a, b) => a.ts - b.ts || a.ordinal - b.ordinal);
      const limit = Math.max(1, Number(capPerSession || 1));
      return {
        messages: eligible.slice(0, limit),
        truncated: eligible.length > limit
      };
    },
    async readOldestMessageTimesSince(sessionIds, sinceMs) {
      const result = new Map();
      for (const sessionId of sessionIds) {
        const oldest = hermesIndexedRows(sessionId)
          .filter((row) => row.role === "user" && row.ts > sinceMs)
          .sort((a, b) => a.ts - b.ts || a.ordinal - b.ordinal)[0];
        if (oldest) {
          result.set(sessionId, oldest.ts);
        }
      }
      return result;
    },
    async readUserMessagesBefore(sessionId, beforeMs, count) {
      return hermesIndexedRows(sessionId)
        .filter((row) => row.role === "user" && row.ts < beforeMs)
        .sort((a, b) => b.ts - a.ts || b.ordinal - a.ordinal)
        .slice(0, Math.max(0, Number(count || 0)))
        .reverse();
    },
    dispose() {}
  };
}

async function createHermesPrimerRawProvider(sessionId) {
  const rows = hermesIndexedRows(sessionId);
  if (rows.length === 0) {
    return null;
  }
  const messages = rows.map((row) => ({
    id: row.id,
    ordinal: row.ordinal,
    role: row.role,
    // Primer seed/orientation code consumes the same raw-message contract as
    // Pi's convertEntriesToRawMessages(): iterable content parts plus a stable
    // source version. The durable Hermes message index intentionally stores
    // searchable canonical text, so replay it as a text part here.
    parts: [{ type: "text", text: row.text }],
    version: row.ts
  }));
  return {
    readMessages() {
      return messages;
    },
    getMessageCount() {
      return messages.length;
    }
  };
}

const dreamerVirtualSessions = new Map();

function dreamerModelRef(model) {
  if (!model || typeof model !== "object") {
    return "";
  }
  const provider = String(model.providerID || "").trim();
  const name = String(model.modelID || "").trim();
  return provider && name ? `${provider}/${name}` : name;
}

function createHermesDreamerClient(parentSession) {
  return {
    session: {
      async list() {
        return [{ id: parentSession.id, cwd: parentSession.projectRoot }];
      },
      async get({ path }) {
        if (path?.id === parentSession.id) {
          return { id: parentSession.id, cwd: parentSession.projectRoot };
        }
        return dreamerVirtualSessions.get(String(path?.id || "")) ?? null;
      },
      async create({ body, query }) {
        const id = `mh-dream-${randomUUID()}`;
        const record = {
          id,
          parentID: body?.parentID ?? parentSession.id,
          title: String(body?.title || "magic-context-dreamer"),
          directory: String(query?.directory || parentSession.projectRoot),
          messages: [],
          childHandle: null
        };
        dreamerVirtualSessions.set(id, record);
        return { id };
      },
      async prompt({ path, body, query, signal }) {
        const id = String(path?.id || "");
        const record = dreamerVirtualSessions.get(id);
        if (!record) {
          throw new Error(`Unknown Hermes Dreamer virtual session: ${id}`);
        }
        const prompt = (body?.parts || [])
          .filter((part) => part?.type === "text")
          .map((part) => String(part.text || ""))
          .join("\n");
        const callbackPromise = hostCallback("dreamer_child_prompt", {
          virtual_session_id: id,
          parent_session_id: parentSession.id,
          title: record.title,
          directory: String(query?.directory || record.directory),
          agent: String(body?.agent || "dreamer"),
          system: String(body?.system || ""),
          prompt,
          model: dreamerModelRef(body?.model)
        });
        let result;
        if (signal) {
          result = await Promise.race([
            callbackPromise,
            new Promise((_, reject) => {
              if (signal.aborted) {
                reject(new Error("Dreamer child prompt aborted"));
                return;
              }
              signal.addEventListener(
                "abort",
                () => reject(new Error("Dreamer child prompt aborted")),
                { once: true }
              );
            })
          ]);
        } else {
          result = await callbackPromise;
        }
        const text = String(result?.text || result?.summary || "");
        if (!text.trim()) {
          throw new Error("Hermes Dreamer child returned no assistant output");
        }
        record.childHandle = result?.handle ?? null;
        const toolParts = Array.isArray(result?.tool_history)
          ? result.tool_history.map((item) => ({
              // Item 517: upstream Magic Context 0.49.91+ (hasCompletedToolCall)
              // requires tool parts to carry state.status === "completed"
              // before a refreshed primer answer is committed; it never reads
              // state.metadata.status. The bridge previously wrote the Hermes
              // child status only into state.metadata.status, so every real
              // Dreamer investigation tool call was invisible to the commit
              // guard and refreshed answers were silently never committed
              // (pin 0.49.90 was the last working version). Map Hermes
              // ok -> completed; keep metadata.status verbatim for
              // observability. error/unknown stay non-completed (fail-closed,
              // same as upstream's own error state).
              type: "tool",
              tool: String(item?.tool_name || "unknown"),
              state: (() => {
                const toolStatus = String(item?.status || "");
                return {
                  status: toolStatus === "ok" ? "completed" : toolStatus,
                  input:
                    item?.tool_input && typeof item.tool_input === "object"
                      ? item.tool_input
                      : {},
                  metadata: {
                    input_bytes: Number(item?.input_bytes || 0),
                    output_bytes: Number(item?.output_bytes || 0),
                    status: toolStatus
                  }
                };
              })()
            }))
          : [];
        record.messages.push({
          info: { role: "assistant", time: { created: Date.now() } },
          parts: [...toolParts, { type: "text", text }]
        });
        return { ok: true };
      },
      async messages({ path, query }) {
        const record = dreamerVirtualSessions.get(String(path?.id || ""));
        if (!record) {
          return [];
        }
        const limit = Math.max(1, Number(query?.limit || record.messages.length || 1));
        return record.messages.slice(-limit);
      },
      async abort({ path }) {
        const id = String(path?.id || "");
        const record = dreamerVirtualSessions.get(id);
        if (record) {
          await hostCallback("dreamer_child_abort", {
            handle: record.childHandle,
            virtual_session_id: id,
            reason: "Magic Context Dreamer aborted the child run"
          });
        }
        return { ok: true };
      },
      async delete({ path }) {
        dreamerVirtualSessions.delete(String(path?.id || ""));
        return { ok: true };
      }
    }
  };
}

async function dreamerExecution(session) {
  const dreamer = session.config.dreamer;
  if (!dreamer || dreamer.disable === true || !mc("isDreamerRunnable")(session.config)) {
    return null;
  }
  await mc("ensureProjectRegisteredFromPiDirectory")(session.projectRoot, db);
  const tasks = mc("buildDreamTaskRuntimeConfigs")(
    dreamer,
    session.config.language
  );
  const client = createHermesDreamerClient(session);
  // Issue #52: without this dep the engine sizes the retrospective scan
  // window from the model context limit (e.g. glm-5.3 ~1.31M tokens), so the
  // assembled prompt always exceeds Hermes' public subagent contract
  // (goal <= 16k + context <= 32k, 48k chars combined) and every run dies at
  // _request_text before any LLM call. 8k tokens keeps the assembled
  // friction-detector prompt at ~39k chars for English prose (~4.9
  // chars/token, measured against the 0.45 estimator). The engine still
  // adapts downward via retrospectiveOverflow when a run overflows.
  const retrospectiveTokensConfig = Number(
    dreamer?.tasks?.retrospective?.usable_input_tokens || 0
  );
  const retrospectiveUsableInputTokens =
    Number.isFinite(retrospectiveTokensConfig) && retrospectiveTokensConfig > 0
      ? Math.floor(retrospectiveTokensConfig)
      : 8000;
  const executor = mc("createDreamTaskExecutor")({
    client,
    sessionDirectory: session.projectRoot,
    openOpenCodeDb: () => null,
    retrospectiveRawProvider: () =>
      createHermesRetrospectiveProvider(session.projectIdentity),
    resolveRetrospectiveUsableInputTokens: () => retrospectiveUsableInputTokens,
    primerRawProviderFactory: createHermesPrimerRawProvider,
    userMemoryCollectionEnabled: mc("userMemoryCollectionEnabled")(dreamer),
    ensureProjectRegistered: (directory, database) =>
      mc("ensureProjectRegisteredFromPiDirectory")(directory, database || db),
    language: session.config.language,
    dreamerModel: dreamer.model,
    mural: session.config.mural,
    memoryInjectionBudgetTokens: Number(
      session.config.memory?.injection_budget_tokens || 4000
    ),
    retinaHandoff: session.config.smart_notes?.retina_handoff === true,
    transformMode: session.config.transform_mode || "ts",
    moduleClient: undefined,
    onProgress: () => {}
  });
  return { dreamer, tasks, executor };
}

async function dreamerRunDue(args) {
  const session = getSession(args);
  const execution = await dreamerExecution(session);
  if (!execution) {
    return { ran: 0, reason: "dreamer-disabled" };
  }
  const ran = await mc("runDueTasksForProject")({
    db,
    projectIdentity: session.projectIdentity,
    tasks: execution.tasks,
    executor: execution.executor
  });
  return {
    ran: Number(ran || 0),
    task_count: execution.tasks.length,
    project_identity: session.projectIdentity
  };
}

async function dreamerRunManual(args) {
  const session = getSession(args);
  const execution = await dreamerExecution(session);
  if (!execution) {
    return { ran: [], failed: [], reason: "dreamer-disabled" };
  }
  const task = String(args.task || "").trim();
  const result = await mc("runManualDream")({
    db,
    projectIdentity: session.projectIdentity,
    tasks: execution.tasks,
    executor: execution.executor,
    ...(task ? { task } : {})
  });
  return result;
}

function doctorScanGateFromEnv(name, fallback) {
  const raw = process.env[name];
  if (raw === undefined || raw === "") {
    return fallback;
  }
  const parsed = Number(raw);
  if (!Number.isFinite(parsed) || parsed <= 0) {
    return fallback;
  }
  return parsed;
}

// R4/U14 (run 589cf794): scan affordability estimation. quick_check reads
// every page of the store sequentially, and DatabaseSync cannot interrupt
// a started statement, so before starting the scan the doctor measures a
// bounded, read-only sample of real data pages and projects the sample's
// read rate across the whole store (main + WAL bytes). Both halves are
// deliberately conservative: the bytes the sample read are counted at a
// per-row floor that undercounts wide rows (so the measured rate is a
// lower bound), and the floor term assumes the most pessimistic
// sequential throughput any local volume provides — a store that could
// not finish in time even at that rate is unaffordable regardless of
// what the sample says. When in doubt the estimate is high and the scan
// is skipped; the WARN names the real numbers and the offline audit.
const SCAN_ESTIMATE_FLOOR_BYTES_PER_MS = (42 * 1024 * 1024) / 1000;
const SCAN_ESTIMATE_SAFETY = 4;
const SCAN_ESTIMATE_SAMPLE_ROWS = 1024;
const SCAN_ESTIMATE_MIN_ROW_BYTES = 64;
const SCAN_ESTIMATE_CANDIDATE_TABLES = 12;

function doctorScanEstimateMs(storeBytes) {
  try {
    if (typeof storeBytes !== "number" || !(storeBytes > 0)) {
      return { ok: false, reason: "store size unmeasured" };
    }
    const floorMs = storeBytes / SCAN_ESTIMATE_FLOOR_BYTES_PER_MS;
    const tables = db
      .prepare(
        "SELECT name FROM sqlite_master " +
          "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' AND rootpage > 0 " +
          "ORDER BY name LIMIT " +
          SCAN_ESTIMATE_CANDIDATE_TABLES
      )
      .all();
    // Sample the widest rowid table we can find cheaply: max(rowid) is a
    // rightmost-seek on each candidate, and the table with the most rows
    // dominates the store's pages, so its rate is the representative one.
    let widest = null;
    for (const row of tables) {
      const name = String(row.name).replaceAll('"', '""');
      try {
        const maxRowid = Number(
          db.prepare(`SELECT max(rowid) AS m FROM "${name}"`).get()?.m
        );
        if (
          Number.isFinite(maxRowid) &&
          maxRowid >= 1 &&
          (!widest || maxRowid > widest.maxRowid)
        ) {
          widest = { name, maxRowid };
        }
      } catch {
        // A table that cannot serve the seek (WITHOUT ROWID, locked,
        // corrupt) is not a candidate; it is skipped, never fatal.
      }
    }
    let sampledBytesPerMs = null;
    if (widest) {
      const start = Math.max(1, widest.maxRowid - SCAN_ESTIMATE_SAMPLE_ROWS + 1);
      const sampleStarted = performance.now();
      const rows = db
        .prepare(
          `SELECT rowid AS r FROM "${widest.name}" ` +
            `WHERE rowid >= ? LIMIT ${SCAN_ESTIMATE_SAMPLE_ROWS}`
        )
        .all(start);
      const sampleMs = performance.now() - sampleStarted;
      if (Array.isArray(rows) && rows.length > 0) {
        const sampleBytes = Math.max(
          rows.length * SCAN_ESTIMATE_MIN_ROW_BYTES,
          4096
        );
        sampledBytesPerMs = sampleBytes / Math.max(sampleMs, 0.05);
      }
    }
    if (sampledBytesPerMs === null) {
      // No table yielded a sample (an empty or unreadable store): trust
      // only the absolute floor.
      return { ok: true, estimateMs: floorMs };
    }
    const sampleMs = (storeBytes / sampledBytesPerMs) * SCAN_ESTIMATE_SAFETY;
    return { ok: true, estimateMs: Math.max(floorMs, sampleMs) };
  } catch (error) {
    return {
      ok: false,
      reason: String(
        error instanceof Error ? error.message : error
      ).slice(0, 120)
    };
  }
}

// Shared result shell for every doctor outcome (plan unit U1): the
// static, store-independent identity fields plus the session-dependent
// fields. runtimeDoctor fills the store evidence; the deferred-bind
// degraded path deliberately fills NONE of it (honest absence — the
// store never opened), per the U16c discipline.
function doctorResultShell(session) {
  return {
    package_version: packageJson.version,
    package_root: packageRoot,
    harness: "hermes",
    supported_series: SUPPORTED_SERIES.join("."),
    core_symbols_ready: missingCoreSymbols.length === 0,
    missing_core_symbols: [...missingCoreSymbols],
    database_health: "unknown",
    scan_mode: "full",
    session_bound: Boolean(session),
    project_identity: session?.projectIdentity ?? null,
    project_root: session?.projectRoot ?? null,
    compaction_enabled: session ? Boolean(session.config.compaction?.enabled) : null,
    config_loaded_from: session ? [...(session.configLoadedFrom || [])] : [],
    config_warnings: session ? [...(session.configWarnings || [])] : [],
    bind_state: currentBindState()
  };
}

function runtimeDoctor(args = {}, scanDeadlineCapS = undefined) {
  const sessionId = String(args.session_id || "");
  const session = sessionId ? sessions.get(sessionId) : null;
  const fullIntegrity = args.full_integrity === true;
  // Bounded-scan gates (R1, finding c7d63424): the live 3.4 GB store made
  // the unbounded quick_check the dominant term of every doctor or probe
  // cycle, starving maestro's single-shot 90 s verdict into rc=124
  // timeouts. Both gates are read once per doctor call from the
  // environment the host copied verbatim (runtime.py's Popen env).
  const scanMaxBytes = doctorScanGateFromEnv(
    "MAGIC_CONTEXT_DOCTOR_SCAN_MAX_BYTES",
    1610612736
  );
  const scanProbeGateMs = doctorScanGateFromEnv(
    "MAGIC_CONTEXT_DOCTOR_SCAN_PROBE_MS",
    2000
  );
  // Scan deadline slice (U14, R4): the projected quick_check must fit
  // inside this many seconds or the scan is never started. Parsed with
  // the same invalid-falls-back-to-default rule as the merged knobs.
  let scanDeadlineS = doctorScanGateFromEnv(
    "MAGIC_CONTEXT_DOCTOR_SCAN_DEADLINE_S",
    45
  );
  if (typeof scanDeadlineCapS === "number" && Number.isFinite(scanDeadlineCapS)) {
    // Late-bind clamp (plan unit U1, R4): a scan that starts after a bind
    // consumed most of the doctor's budget must not overrun the wall —
    // clamp the effective deadline to the remaining budget.
    scanDeadlineS = Math.min(scanDeadlineS, Math.max(0, scanDeadlineCapS));
  }
  let databaseHealth = "unknown";
  let scanMode = "full";
  let storeBytes = null;
  let walBytes = null;
  let scanEstimateMs = null;
  let scanBudgetMs = null;
  let probeMs = null;
  try {
    // Size gate (U16a, R6): main file plus WAL sibling. The merged gate
    // counted logical pages of the main file only, so a small main file
    // with an oversized write-ahead log slipped past it and started the
    // very unaffordable scan the gate exists to prevent. Resolving the
    // path read-only through pragma_database_list and statSync never
    // opens or writes the store, so it cannot checkpoint the WAL or
    // contend a live writer; an unmeasurable size falls back to logical
    // pages, and unmeasured stays unmeasured (never evidence of small).
    try {
      const mainFile = db
        .prepare("SELECT file FROM pragma_database_list WHERE name = 'main'")
        .get()?.file;
      if (typeof mainFile === "string" && mainFile.length > 0) {
        const mainBytes = statSync(mainFile).size;
        walBytes = 0;
        try {
          walBytes = statSync(`${mainFile}-wal`).size;
        } catch {
          // No WAL sibling next to the store: an honest zero.
        }
        storeBytes = mainBytes + walBytes;
      }
    } catch (error) {
      // fall through to the logical-page fallback
    }
    if (storeBytes === null) {
      try {
        const pageSize = Number(db.prepare("PRAGMA page_size").get()?.page_size);
        const pageCount = Number(db.prepare("PRAGMA page_count").get()?.page_count);
        if (pageSize > 0 && pageCount > 0) {
          storeBytes = pageSize * pageCount;
          walBytes = 0;
        }
      } catch (error) {
        // An unmeasured size is not evidence of an over-gate store; the
        // probe and the scan below decide the health.
      }
    }
    // Contention gate: time a single catalog read. A probe that cannot
    // fit in the gate means quick_check cannot fit either — degrade
    // honestly instead of burning the caller's budget.
    try {
      const probeStarted = performance.now();
      db.prepare("SELECT count(*) FROM sqlite_master").get();
      probeMs = performance.now() - probeStarted;
    } catch (error) {
      if (!fullIntegrity) {
        databaseHealth =
          "skipped:probe-error " +
          (error instanceof Error ? error.message : String(error));
        scanMode = "metadata";
      }
    }
    if (databaseHealth === "unknown" && !fullIntegrity) {
      if (storeBytes !== null && storeBytes > scanMaxBytes) {
        databaseHealth = `skipped:store-size ${storeBytes} > ${scanMaxBytes}`;
        scanMode = "metadata";
      } else if (probeMs !== null && probeMs > scanProbeGateMs) {
        databaseHealth = `skipped:probe-ms ${probeMs} > ${scanProbeGateMs}`;
        scanMode = "metadata";
      }
    }
    if (databaseHealth === "unknown" && !fullIntegrity) {
      // Affordability gate (U14, R4 — the residual window the merged
      // rider left open): a sub-gate store under contention can still be
      // too slow to scan inside the verdict budget, and quick_check
      // cannot be interrupted once started, so an unaffordable scan must
      // never start. A miss (or an estimation failure) degrades to the
      // metadata shape with the real numbers in the health string.
      scanBudgetMs = Math.round(scanDeadlineS * 1000);
      const estimate = doctorScanEstimateMs(storeBytes);
      scanEstimateMs = estimate.estimateMs;
      if (!estimate.ok || estimate.estimateMs > scanBudgetMs) {
        databaseHealth = estimate.ok
          ? `skipped:deadline ${Math.round(estimate.estimateMs)} > ${scanBudgetMs}`
          : `skipped:deadline estimate-error ${estimate.reason} > ${scanBudgetMs}`;
        scanMode = "budgeted";
      }
    }
    if (databaseHealth === "unknown") {
      const rows = db.prepare("PRAGMA quick_check").all();
      const first = rows?.[0];
      databaseHealth = String(
        first?.quick_check ?? first?.integrity_check ?? Object.values(first || {})[0] ?? "unknown"
      );
    }
  } catch (error) {
    databaseHealth = "error:" + (error instanceof Error ? error.message : String(error));
  }
  const result = doctorResultShell(session);
  result.database_health = databaseHealth;
  result.scan_mode = scanMode;
  if (storeBytes !== null) {
    result.store_bytes = storeBytes;
  }
  if (probeMs !== null) {
    result.probe_ms = probeMs;
  }
  if (walBytes !== null) {
    result.wal_bytes = walBytes;
  }
  if (scanBudgetMs !== null) {
    result.scan_budget_ms = scanBudgetMs;
  }
  if (scanEstimateMs !== null) {
    result.scan_estimate_ms = Math.round(scanEstimateMs);
  }
  return result;
}

let nextHostCallbackId = 1;
const pendingHostCallbacks = new Map();

function hostCallback(method, params = {}) {
  const callbackId = nextHostCallbackId++;
  return new Promise((resolvePromise, rejectPromise) => {
    pendingHostCallbacks.set(callbackId, {
      resolve: resolvePromise,
      reject: rejectPromise
    });
    process.stdout.write(JSON.stringify({
      type: "host_callback",
      callback_id: callbackId,
      method,
      params
    }) + "\n");
  });
}

function resolveHostCallback(message) {
  const callbackId = Number(message.callback_id);
  const pending = pendingHostCallbacks.get(callbackId);
  if (!pending) {
    return;
  }
  pendingHostCallbacks.delete(callbackId);
  if (message.error) {
    const text =
      typeof message.error === "object"
        ? String(message.error.message || "host callback failed")
        : String(message.error);
    pending.reject(new Error(text));
  } else {
    pending.resolve(message.result);
  }
}

// Deferred-bind degraded result (plan unit U1, R2): the bind did not
// resolve within the doctor's remaining budget (or failed on the
// transient-lock family). Store evidence is honestly absent — no
// store_bytes, no probe_ms: the store never opened — and the health
// string quotes the waited/budget numbers for the WARN row.
function deferredBindDegraded(controller, startedAt, bindWaitS) {
  const waitedMs = Math.max(0, Date.now() - startedAt);
  const budgetMs =
    typeof bindWaitS === "number" && Number.isFinite(bindWaitS)
      ? Math.max(0, Math.round(bindWaitS * 1000))
      : null;
  let health =
    "skipped:bind-contention bind pending after " +
    Math.round(waitedMs) +
    "ms (budget " +
    (budgetMs === null ? "unbounded" : String(budgetMs) + "ms") +
    ")";
  if (controller.contentionDetail) {
    health += " — " + String(controller.contentionDetail).slice(0, 160);
  }
  const result = doctorResultShell(null);
  // The degraded lane's bind_state is the pinned contract shape
  // ("pending"), NOT the controller's live state: when the caller's
  // race timer and the controller's tightened mutex deadline fire near
  // simultaneously, the controller may already have recorded a
  // contention-classified failure by the time this result is composed
  // (observed on a slower GitHub runner 2026-10-31, CI-only). The
  // verdict's semantics are "bind still pending under contention" —
  // evidence about load, never a concluded bind failure (U16c honesty;
  // the Python contract pins bind_state "pending" in this shape).
  result.bind_state = "pending";
  result.database_health = health;
  result.scan_mode = "bind-pending";
  result.bind_waited_ms = Math.round(waitedMs);
  if (budgetMs !== null) {
    result.bind_budget_ms = budgetMs;
  }
  return result;
}

// Doctor RPC dispatcher (plan unit U1): in session mode identical to
// runtimeDoctor; in the deferred-bind role it bounds the bind wait by
// the caller-passed bind_wait_s (absent => await indefinitely,
// preserving legacy semantics for any other caller), clamps the scan
// deadline to the remaining budget on late binds, classifies transient
// contention into the degraded lane, and rethrows fence/non-transient
// failures for the typed FAIL lanes (R3).
async function doctorDispatch(args) {
  if (!DEFER_BIND || deferredBindController === null) {
    return runtimeDoctor(args);
  }
  const controller = deferredBindController;
  const bindWaitS = args.bind_wait_s;
  const hasBindWait =
    typeof bindWaitS === "number" && Number.isFinite(bindWaitS) && bindWaitS >= 0;
  const startedAt = Date.now();
  if (hasBindWait) {
    // First belt: the bind's own deadlines derive from the caller's
    // budget, so the bind can never outrun the verdict budget; the
    // response race below is the second belt.
    controller.tightenDeadline(startedAt + Math.round(bindWaitS * 1000));
  }
  if (controller.state === "pending") {
    if (hasBindWait) {
      await Promise.race([
        controller.settled,
        sleepAsync(Math.max(0, Math.round(bindWaitS * 1000)))
      ]);
    } else {
      await controller.settled;
    }
  }
  if (controller.state === "bound") {
    let scanDeadlineCapS;
    if (hasBindWait) {
      const remainingMs = Math.round(bindWaitS * 1000) - (Date.now() - startedAt);
      scanDeadlineCapS = Math.max(0, remainingMs / 1000);
    }
    return runtimeDoctor(args, scanDeadlineCapS);
  }
  if (controller.state === "failed") {
    if (controller.failure && controller.failure.bindContention) {
      return deferredBindDegraded(controller, startedAt, hasBindWait ? bindWaitS : null);
    }
    throw controller.failure;
  }
  // Still pending: the bounded wait expired, or the controller was
  // cancelled as the sidecar exits — degraded lane, never a FAIL.
  return deferredBindDegraded(controller, startedAt, hasBindWait ? bindWaitS : null);
}

const methods = {
  hello: async () => ({
    package_root: packageRoot,
    package_version: packageJson.version,
    harness: "hermes",
    bind_state: currentBindState()
  }),
  doctor: async (args) => doctorDispatch(args),
  dreamer_tool_schemas: async () => dreamerToolSchemas(),
  bind,
  model_update: async (args) => updateModel(args),
  usage_update: async (args) => updateUsage(args),
  observe: async (args) => observe(args),
  maintenance_run: async (args) => maintenanceRun(args),
  render_context: async (args) => renderContext(args),
  tool: executeTool,
  pressure_state: async (args) => pressureState(args),
  historian_decide: async (args) => historianDecision(args),
  historian_prepare: async (args) => historianPrepare(args),
  historian_renew: async (args) => historianRenew(args),
  historian_publish: async (args) => historianPublish(args),
  historian_abort: async (args) => historianAbort(args),
  memory_context: async (args) => memoryContext(args),
  dreamer_run_due: async (args) => dreamerRunDue(args),
  dreamer_run_manual: async (args) => dreamerRunManual(args),
  close: async () => {
    if (db === null) {
      // Deferred-bind role with the bind unresolved: nothing is open —
      // a clean no-op so the doctor teardown path stays simple.
      return { closed: true };
    }
    mc("closeQuietly")(db);
    return { closed: true };
  }
};

const lines = createInterface({ input: process.stdin, crlfDelay: Infinity });
let requestChain = Promise.resolve();

async function handleTopLevelRequest(request) {
  try {
    if (
      DEFER_BIND &&
      db === null &&
      request.method !== "hello" &&
      request.method !== "doctor" &&
      request.method !== "close"
    ) {
      throw new Error(
        "Method '" + String(request.method || "") + "' is not available " +
        "in the deferred-bind sidecar role before the shared-store bind " +
        "resolves"
      );
    }
    const method = methods[request.method];
    if (!method) {
      throw new Error("Unknown runtime method: " + String(request.method || ""));
    }
    const result = await method(request.params || {});
    process.stdout.write(JSON.stringify({ id: request.id, result }) + "\n");
  } catch (error) {
    process.stdout.write(JSON.stringify({
      id: request?.id ?? null,
      error: {
        message: error instanceof Error ? error.message : String(error),
        stack: process.env.MAGIC_HERMES_DEBUG && error instanceof Error
          ? error.stack
          : undefined
      }
    }) + "\n");
  }
}

lines.on("line", (line) => {
  if (!line.trim()) {
    return;
  }
  let message;
  try {
    message = JSON.parse(line);
  } catch (error) {
    process.stdout.write(JSON.stringify({
      id: null,
      error: { message: "Invalid runtime request JSON" }
    }) + "\n");
    return;
  }
  if (message?.type === "host_callback_result") {
    resolveHostCallback(message);
    return;
  }
  requestChain = requestChain.then(() => handleTopLevelRequest(message));
});

await new Promise((resolveClose) => {
  lines.on("close", () => {
    // Close-path cancellation (plan unit U1): a doctor sidecar whose
    // bind is still pending must exit at its next checkpoint, not
    // linger on the 90 s mutex deadline after the verdict rendered.
    if (deferredBindController !== null) {
      deferredBindController.cancel();
    }
    resolveClose();
  });
});
await requestChain;
for (const pending of pendingHostCallbacks.values()) {
  pending.reject(new Error("Runtime input closed during host callback"));
}
pendingHostCallbacks.clear();
