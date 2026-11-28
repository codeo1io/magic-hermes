---
title: fix: Magic Context historian writer-contention retry + lineage salvage
type: fix
status: active
date: 2026-11-28
origin: spool:delegate/1f818a62d9b64edca18cf079d010da3e-brainstorm-historian-writer-contention-approaches.md
---

# fix: Magic Context historian writer-contention retry + lineage salvage

**Target repo:** magic-hermes (this worktree; canonical `/work/projects/magic-hermes`)

## Overview

The `phase1.context.operational` finding (d59758598379) re-opened on 2026-11-28 because historian run 67710 failed with `SqliteAcquisitionBusyError` ("SQLite writer acquisition remained busy", SQLITE_BUSY) — a transient writer-lock acquisition failure on the shared 10.7 GB WAL `context.db`. The historian pass is invoked and its failure row recorded by magic-hermes (`engine.py::_run_historian_pass`), so the owner-repo fix is a bounded, failure-family-aware retry at that seam, plus honest doctor telemetry for residual contention. Two lineage obligations ride the same landing: the dangling `da9a080` salvage estate (validated boot-transient severity policy, one GC away from loss) and a re-derived store-readability fence test (lane-5's implementation was lost; its design and fence empirics survive).

## Problem Frame

Maestro's evaluator counts any *active* failed `historian_runs` row (leading failure streak of newest rows) as an operational failure; one transient SQLITE_BUSY therefore flips the contract to FAIL for 1–2 evaluations, re-opens the finding, and burns a full conductor lane (this is the 9th lineage run). The existing `mh_historian_classification_guard` deliberately passes *reasoned* failures through untouched — correct honesty, which is why the fix must prevent the failure (retry), not reclassify it. Writer-contention is the chronic failure family (20× "database is locked" in October; quiet 10-26→11-28; resumed today). The same long-exclusive-hold enabler produced the reader "state unreadable" class (4 events 11-27/28) that lane 5 targeted — its code is lost, so a minimal fence test is re-derived here. (see origin: brainstorm artifact, spool — untracked in this repo; full census and mechanism evidence there)

## Requirements Trace

- R0. Owner-repo fix in magic-hermes; no maestro-side workaround, no vendored-plugin patch.
- R1. Preserve swim lanes and authority boundaries (no adapter internals, no evaluator changes).
- R2. Normal CE/Conductor workflow (run branch, checkpoints, fold gates).
- R3. Regression tests reproducing the failure class (writer-acquisition retry; reader-shape fence).
- R4. Targeted + full validation before landing.
- R5. Lineage adoption: anchor and fold the validated-but-unlanded `da9a080` estate.
- R6. Commit + push through the normal workflow (implement/fold phases own this).
- R7. Structural prevention over runtime healing (retry is prevention at the seam; deeper enabler work is census-gated and deferred).

## Scope Boundaries

- No changes to maestro (`/work/projects/maestro`) — evaluator contract is read-only reference.
- No changes to the vendored `@cortexkit/pi-magic-context` plugin (unpatchable per OPS-03).
- No reclassification of genuine failures (guard contract stays: reasoned failures pass through).
- No store schema changes (no new tables/triggers on `context.db`).
- No host capacity, I/O, or pending-ops work.

### Deferred to Separate Tasks

- **Banked U4 execution** (bound-the-doctor: outer wall, typed budget verdict, deadline-guarded stdin writes, process-group reap — `docs/plans/2026-11-24-001-fix-magic-context-doctor-closure-confirmation-plan.md`): successor lane. Its severity wording must be reconciled with the salvaged estate's (both target the doctor-verdict class); where they diverge, prefer the banked U4 wording at that time. This run folds the salvaged estate as-is (validated lineage) and records the fork.
- **Lock-window census sampler + structural enabler work** (PASSIVE-only checkpoint policy, crash hygiene, store keeper): successor lane, gated on census. Until then the Unit 3 doctor WARN family is the standing contention-visibility proxy (24 h window over failure rows).
- **Upstream contribution** to cortexkit (writer-acquisition retry/backoff), pending-ops backlog drain.

## Context & Research

### Relevant Code and Patterns

- `src/magic_hermes/engine.py` — `_run_historian_pass` (:334-520): `historian_prepare` (:389) → lease-renew thread (:400-420) → model completion → `historian_publish` (:442 initial, :456 repair pass, :461 editor pass) → generic `except Exception` records `terminal_outcome` via `_historian_failure_reason` (:36) → `finally` sends `historian_abort` with the outcome when `prepared_started and not published_ok`. `_host_budget.checkpoint()/tick()` discipline throughout; `HostBudgetExceeded` unwinds as a benign "aborted" row. **This is the retry seam.**
- `src/magic_hermes/historian_guard.py` — store-boundary doctrine + `make_fixture_db`/`verify_guard_semantics` fixture-probe test pattern to mirror.
- `src/magic_hermes/cli.py` — `partial_coverage_success_rows_24h` (:417-434, 24 h-window doctor counter pattern) and the guard-status WARN family (:649-686, WARN family + unreadable/error handling + summary row registration).
- Tests: `tests/test_engine.py` (`FakeClient`), `tests/test_runtime_integration.py` (`callback(method, params)` fakes already exercising `historian_prepare`/`historian_publish` at 12+ sites), `tests/test_historian_guard.py` (fixture pattern), `tests/test_doctor_contract.py` (doctor contract pins).

### Institutional Learnings

- `docs/solutions/test-failures/ci-battery-historian-readiness-fresh-runners-2026-09-29.md` — CI battery historian-readiness constraints.
- Lane-history traps (from conductor memory, re-verified this session): worktree test runs need `PYTHONPATH=src`; `uv run` rewrites `uv.lock` — revert immediately; static lane has 6 pre-existing base findings (memory-provider-dir) — escalate, never fix in-run.
- Fence empirics (estate-established, lane-5 memory): in WAL mode the only deterministic `mode=ro` reader-blocker is a live holder in `PRAGMA locking_mode=EXCLUSIVE` + held `BEGIN IMMEDIATE` (~8 s busy-timeout failure when engaged pre-scan; ~5 s wal-index retry when engaged mid-scan, `failing_query=historian_runs`); stale-`-shm` (SIGKILLed holder), grown WAL, and concurrent writers all read clean.

### External References

- None needed — the technology layer (sqlite3 WAL semantics, the repo's own retry/lease patterns) is fully established locally.

## Prior-Art Survey

```json
{
  "schema_version": 2,
  "verdict": "extend",
  "scope": "src/magic_hermes (engine, cli, historian_guard, db_toolkit) + tests/",
  "freshness": {
    "vcs_reference": "a103cdb0b2e99f1b152f0eb5a1d72cf7e39c66c2"
  },
  "budget": {
    "max_search_passes": 2,
    "max_candidate_inspections": 6,
    "exhausted": false
  },
  "candidates": [
    {
      "path_or_symbol": "src/magic_hermes/engine.py::_run_historian_pass",
      "description": "historian pass orchestration: prepare/lease/publish/abort client calls and the failure-row recording path",
      "disposition": "extend"
    },
    {
      "path_or_symbol": "src/magic_hermes/historian_guard.py",
      "description": "store-boundary guard doctrine; fixture + semantic-verification test pattern",
      "disposition": "reuse"
    },
    {
      "path_or_symbol": "src/magic_hermes/cli.py::partial_coverage_success_rows_24h + guard-status WARN family",
      "description": "24 h-window doctor counter and WARN-family registration pattern",
      "disposition": "extend"
    },
    {
      "path_or_symbol": "da9a080 (+2b70520 range, base bfeb007)",
      "description": "validated, never-folded boot-transient severity estate: cli.py +208, test_doctor_contract.py +389, README +22, plan doc +312",
      "disposition": "reuse"
    },
    {
      "path_or_symbol": "docs/plans/2026-11-24-001-fix-magic-context-doctor-closure-confirmation-plan.md (banked U4)",
      "description": "bound-the-doctor design + 9-scenario matrix for the doctor-verdict class",
      "disposition": "insufficient",
      "insufficiency_reason": "full U4 execution is a large separate surface deferred to a successor lane; this run folds the salvaged estate and records the wording-reconciliation fork"
    }
  ]
}
```

## Key Technical Decisions

- **Retry at the engine seam, not the store boundary**: the failure is a client-call exception; the engine already owns call orchestration, budget checkpoints, lease health, and failure recording. Store-boundary tricks (triggers) cannot retry a writer acquisition.
- **Family-gated, bounded retry**: only acquisition-contention signatures (`SqliteAcquisitionBusyError`, `SQLITE_BUSY`, "database is locked", "writer acquisition remained busy") are retried — a conservative allowlist matching the recorded row format. Lease-loss, output rejection, stream errors, and `HostBudgetExceeded` keep today's semantics exactly.
- **Retry is idempotent-safe**: SQLITE_BUSY on *acquisition* means nothing was written; `historian_prepare` re-acquires the same session lease. Publish retries additionally require lease health (new flag maintained by the renew thread) because the compartment lease must still be ours.
- **Honest telemetry**: exhausted retries fall through to the existing `except Exception` path — the failure row format is unchanged byte-for-byte. Retried-then-succeeded passes leave no failure row (by design); visibility of residual contention comes from the Unit 3 doctor WARN family over the 24 h failure-row window, not from a new store surface.
- **Salvage replays the full range**: `2b70520` (implement-1 checkpoint) then `da9a080` (its terminal-estate child), not `da9a080` alone. Verified drift: `cli.py` and `tests/test_doctor_contract.py` are byte-identical `bfeb007`→`a103cdb` — the estate's core files rebase cleanly; only `README.md` (14 drifted lines) may conflict trivially; the added plan-doc filename is distinct from master's (clean add).
- **Fence test re-derived from estate empirics**, not re-researched: the five pinned scenarios (exclusive holder pre-scan/mid-scan, stale-shm, grown WAL, concurrent writers).

## Assumptions

- Maestro's evaluation cadence stays ~1–2 min and its active-failure semantics (leading streak) unchanged; the closure contract (PASS + 3 subsequent PASS) is evaluated against the current evaluator code read this session.
- Retry constants (2 extra attempts, ~0.5 s/1.5 s backoff) are module-level and monkeypatchable; no new env-var surface.
- The `da9a080` estate's tests still pass on the new base given zero drift in their touched files; if the battery surfaces interactions, reconciliation happens in-run before fold (R4 covers it).
- The conductor implement phase, not this plan, owns branch/commit/push mechanics (R6).

## Open Questions

### Resolved During Planning

- Where the retry lives: `engine.py` seam (verified owner of the calls and the recording path).
- Whether the guard can silence transient failures: no — dishonest telemetry; prevention instead (verified guard contract).
- Salvage drift risk: none for the estate's core files (verified zero drift `bfeb007`→`a103cdb`); README trivial.
- Which predecessor work exists: lane-5 code lost (verified absent everywhere); lane-4 estate survives as `2b70520` + dangling `da9a080` (verified).

### Deferred to Implementation

- Exact retry constants (attempts/backoff ceilings) — tune against the fixture tests' timing behavior.
- Whether the salvage's README hunk applies clean or needs manual merge (14 drifted lines) — resolved at rebase time.
- Precision of the contention allowlist (whether upstream also raises other SQLITE_BUSY spellings on this path) — enumerate from the vendored dist at implementation time and extend the matcher conservatively.

## Implementation Units

- [ ] **Unit 1: Salvage-rescue and fold the `da9a080` boot-transient severity estate**

**Goal:** Anchor the dangling commit, replay the validated estate onto the current base, and land it — discharging R5 and healing the doctor-verdict class (fired 1×/day on 11-24/25).

**Requirements:** R5, R2, R4, R3 (estate carries its own 389-line test suite)

**Dependencies:** None — **execute first**; the anchor step must happen before any other unit (GC risk).

**Files:**
- Modify: `src/magic_hermes/cli.py` (+208, from estate)
- Test: `tests/test_doctor_contract.py` (+389, from estate)
- Modify: `README.md` (+22, from estate; possible trivial conflict — master drifted 14 lines)
- Create: `docs/plans/2026-11-24-001-fix-doctor-boot-transient-severity-plan.md` (+312, from estate; distinct filename, clean add)
- Ref: anchor branch `salvage/run-9f3d6bce2fc6-da9a080` at `da9a080`

**Approach:**
- Step 1 (immediately): create the anchor branch at `da9a080` so the estate is GC-safe (lane-5 precedent: unanchored work dies with its worktree).
- Step 2: verify `da9a080`'s parent chain (`git log --oneline da9a080 -3`), then replay the full range onto the run branch — `2b70520` first, then `da9a080` — via cherry-pick or rebase (`bfeb007..da9a080`), never `da9a080` alone (it would carry only the implement-2 delta).
- Step 3: resolve the README conflict if it appears; verify the estate's severity wording against the banked U4 design and record any divergence in the plan's Deferred section (do not rewrite the estate to U4 wording this run).
- Step 4: run the estate's doctor-contract suite plus targeted/full battery at the new base (see Validation Strategy).

**Patterns to follow:** estate's own `run_doctor` verdict-path changes (`_shared_store_lane_skew`, `partial_coverage_success_rows_24h`, `run_doctor` hunks — verified zero drift against this base).

**Test scenarios:**
- Integration: estate's 389-line `test_doctor_contract.py` suite passes unmodified on the new base (zero drift verified at plan time).
- Happy path: doctor output shape unchanged apart from the severity-policy rows the estate adds; boot-transient corroborated-severity behavior matches the estate's plan doc.
- Regression: existing master doctor rows (guard-status, partial-coverage, provenance families) still render with unchanged PASS/WARN semantics.

**Verification:**
- `salvage/run-9f3d6bce2fc6-da9a080` exists as a ref; the estate's tree content is present on the run branch; estate tests + battery green; KTD13 changed_surfaces attestation includes the estate files with salvage provenance disclosed in `covered_surfaces`.

- [ ] **Unit 2: Writer-acquisition contention family + bounded retry in the historian pass**

**Goal:** Transient SQLITE_BUSY writer-acquisition failures stop producing failed `historian_runs` rows: the pass retries them within budget and succeeds, or fails exactly as today (honest row, unchanged format).

**Requirements:** R0, R3, R7; advances the closure contract directly.

**Dependencies:** None (different files from Unit 1; parallel-safe).

**Files:**
- Modify: `src/magic_hermes/engine.py`
- Test: `tests/test_engine.py` (FakeClient), `tests/test_runtime_integration.py` (callback fakes)

**Approach:**
- Add a module-level classifier next to `_historian_failure_reason`: returns True only for acquisition-contention signatures (`SqliteAcquisitionBusyError` class name, or message carrying `SQLITE_BUSY` / "database is locked" / "writer acquisition remained busy"). Conservative allowlist; enumerate the vendored dist's SQLITE_BUSY spellings at implementation time and extend only within the family.
- Add a bounded retry wrapper used by `historian_prepare` and all three `historian_publish` call sites (initial/repair/editor): up to 2 extra attempts, short jittered backoff (module constants, monkeypatchable), `_host_budget.checkpoint()` before each attempt; `HostBudgetExceeded` propagates unwrapped (benign-abort semantics preserved); non-contention exceptions re-raise immediately.
- Publish retries additionally require lease health: add a flag maintained by `renew_lease` (set on lease loss / renewal failure); when unhealthy, do not retry — unwind through the existing abort path.
- Do NOT wrap `historian_abort`, `historian_renew`, `bind`, `model_update`.
- Warn-log each retry (attempt n, elapsed) for ops observability; exhausted retries fall through to the unchanged `except Exception` recording path.

**Execution note:** Write the failing retry tests first against the FakeClient/callback harness (test-first; the harness already simulates prepare/publish call sequences).

**Patterns to follow:** `_historian_failure_reason` (module-level, bounded summary); `_host_budget` checkpoint/tick discipline; `test_runtime_integration.py` callback fakes.

**Test scenarios:**
- Happy path: `historian_prepare` raises `SqliteAcquisitionBusyError` once, then succeeds → pass proceeds; no failure row; retry warn-logged once.
- Happy path: `historian_publish` (initial site) raises a "database is locked" family error once, then succeeds → published ok; compression proceeds.
- Happy path: repair-pass and editor-pass publish sites each retry once on contention and succeed.
- Error path: all attempts raise contention → existing behavior preserved: reasoned failed row via `_historian_failure_reason` (format unchanged), `historian_abort` carries the outcome, return None.
- Error path: prepare raises a non-contention error (e.g. `EmptyStreamError`-class, output-rejection shape) → no retry, immediate fail as today.
- Error path: publish contention with lease already lost (renew flag set) → no retry; abort path unwinds.
- Edge case: `HostBudgetExceeded` raised mid-retry → propagates as benign "aborted" (no failed row), identical to current budget semantics.
- Edge case: backoff bounded — total added wall-clock ≤ configured ceiling (assert with patched constants).

**Verification:**
- New tests green; full engine/runtime test files green; a fixture-driven demonstration that a one-off contention no longer yields a `historian_runs` failure row.

- [ ] **Unit 3: Doctor WARN family for historian writer-contention (24 h window)**

**Goal:** Residual writer-contention stays visible in every doctor cycle: a WARN family counting 24 h acquisition-family failure rows, so the deferred census/structural work has a standing signal and regressions surface as WARN (not FAIL).

**Requirements:** R3 (observability of the failure class), R0 (doctor is owner-repo surface).

**Dependencies:** Unit 1 (same files: `cli.py`, `test_doctor_contract.py` — land after the salvage to avoid same-file merge friction); conceptually pairs with Unit 2's family taxonomy.

**Files:**
- Modify: `src/magic_hermes/cli.py`
- Test: `tests/test_doctor_contract.py`

**Approach:**
- Add `writer_contention_failure_rows_24h(db_path)` mirroring `partial_coverage_success_rows_24h` (:417-434): read-only count of `historian_runs` rows with `status='failed'`, `created_at >= now-24h`, and `failure_reason` matching the contention family (LIKE patterns on `SqliteAcquisitionBusyError` / `database is locked` — same allowlist vocabulary as Unit 2).
- Register a doctor WARN family mirroring the guard-status family (:649-686): WARN with the count when > 0; store-unreadable → WARN with the error (same handling shape); zero → no row or PASS-row per the family convention; counts toward the doctor summary WARN tally (doctor_ok unaffected — scan keys on FAIL only).

**Patterns to follow:** guard-status WARN family structure (including the unreadable/error arm); `partial_coverage_success_rows_24h` counter shape.

**Test scenarios:**
- Happy path: fixture store with 2 contention failure rows inside 24 h → WARN row with count 2; doctor summary WARN tally +1; rc 0.
- Happy path: fixture store with contention rows older than 24 h only → no WARN (window respected).
- Edge case: marker/noop rows and non-contention failure rows are NOT counted (family filter precision).
- Error path: unreadable/absent store → WARN-unreadable arm, doctor still completes rc 0.
- Integration: doctor contract pins the new family in the summary list (update the contract test accordingly).

**Verification:**
- Doctor contract tests green; manual doctor run against the live store renders the family with today's residual count (expected small; run 67710 ages out after 24 h).

- [ ] **Unit 4: Store-readability fence test (re-derived lane-5 fence, reader class)**

**Goal:** Permanent deterministic regression anchor for the reader "state unreadable" class (4 events 11-27/28): a `mode=ro` reader replicating maestro's probe shape must fail *bounded* (never hang, never corrupt) under adversarial lock fixtures, and read clean under benign conditions.

**Requirements:** R3 (failure-class regression coverage for the sibling class), R7 (the fence is the closure contract's deterministic re-verification anchor).

**Dependencies:** None (new test file; reuses `historian_guard` fixtures).

**Files:**
- Test: `tests/test_store_readability.py` (recreate — lane-5's file was lost)
- Ref: `src/magic_hermes/historian_guard.py` (`make_fixture_db`), `src/magic_hermes/db_toolkit.py`

**Approach:**
- Fixture: production-shaped `historian_runs` store via `make_fixture_db`; reader replicates maestro's probe contract (`mode=ro` URI, `busy_timeout=8000`, `query_only=ON`, fixed query sequence ending at the `historian_runs` read).
- Pin the five estate empirics as scenarios (below). Use subprocess/threads for holders with hard teardown; keep each scenario's runtime bounded well under the 8 s budget; skip-vs-fail policy: infrastructure limitations (e.g. no EXCLUSIVE support) mark the scenario skipped with reason, never silently pass.
- Assert: blocked scenarios fail within the busy-timeout budget with the expected failing query; benign scenarios complete the full sequence clean.

**Patterns to follow:** `verify_guard_semantics` fixture-probe style; `tests/test_bind_lock_race.py` (concurrency-test conventions in this repo).

**Test scenarios:**
- Error path: live holder in `PRAGMA locking_mode=EXCLUSIVE` + held `BEGIN IMMEDIATE` engaged before the scan → reader fails at ~busy-timeout bound (~8 s), exception is SQLITE_BUSY family.
- Edge case: same holder engaged mid-scan (hold-before-hook) → wal-index retry fires ~5 s, bounded within budget, `failing_query=historian_runs`.
- Happy path: stale-`-shm` store (holder SIGKILLed) → reads clean (no exception).
- Happy path: grown WAL store → reads clean.
- Integration: concurrent writers active → reader never blocked beyond budget; sequence completes.

**Verification:**
- Fence suite green and deterministic (repeat runs stable); total suite wall-clock bounded (seconds, not minutes).

## System-Wide Impact

- **Interaction graph:** `engine.py` retry touches the historian pass only; lease thread gains a health flag consumed by the retry wrapper; doctor gains one WARN family (summary WARN tally shifts — scan keys on FAIL, unaffected).
- **Error propagation:** unchanged for every non-contention family; contention-family errors either resolve inside the pass or surface through the existing reasoned-failure row + abort path, format preserved.
- **State lifecycle risks:** publish retries must not double-publish — safe because acquisition-phase SQLITE_BUSY means nothing was written, and lease health is required; lease TTL (5 min) vs pass budget unchanged.
- **API surface parity:** doctor JSON output gains one family row (consumers: maestro scan reads `doctor_summary` counts only; hermes operators read full output) — no contract break; document the row in README as part of Unit 1's README fold.
- **Integration coverage:** the estate's doctor-contract suite + the new fence + retry fixtures cross-check the three touched layers (verdict path, pass orchestration, store semantics).
- **Unchanged invariants:** `mh_historian_classification_guard` DDL and semantics; failure-row format; `HostBudgetExceeded` benign-abort behavior; maestro evaluator; vendored plugin.

## Risks & Dependencies

| Risk | Mitigation |
|------|------------|
| `da9a080` garbage-collected before Unit 1 anchors it | Unit 1 executes first; anchor branch is its first action |
| Salvage range replayed partially (`da9a080` without `2b70520`) | Plan pins full-range replay; verify parent chain before cherry-pick |
| Retry masks a deeper contention regression (silent success while holds worsen) | Unit 3 WARN family keeps 24 h contention visible; exhausted retries still write honest rows |
| Publish retry double-publishes after a mid-transaction error | Family allowlist (acquisition signatures only) + lease-health gate |
| Retry extends pass wall-clock under host budget pressure | `_host_budget.checkpoint()` between attempts; `HostBudgetExceeded` propagates as benign abort |
| Estate tests interact with Unit 3's new doctor row (same files) | Unit 3 lands after Unit 1 and updates the contract pins in the same change |
| Fence fixtures flaky on loaded hosts (timing) | Hard teardown, bounded budgets, skip-with-reason policy; timing assertions use bounds, not exact values |

## Documentation / Operational Notes

- README: Unit 1's estate already carries the +22 severity-family paragraph; Unit 3's WARN family should be added to the same doctor-families list while folding.
- No rollout/monitoring beyond the doctor family itself; ops can watch WARN counts for contention trend until the census-gated structural lane lands.
- KTD13 fold attestation: declare changed_surfaces from the engine delta (`git diff --name-only <base> <run-branch>`), disclose salvage provenance in `covered_surfaces`/summary (structured fields, not prose).
- Validation strategy (all units): targeted = touched test files; full battery `tests/` with `PYTHONPATH=src` (worktree trap: canonical `.venv` editable-installs point at canonical src); revert any `uv.lock` rewrite immediately and re-verify the validation digest; static lane's 6 pre-existing memory-provider-dir findings are escalated, never fixed in-run.

## Sources & References

- **Origin document:** spool `delegate/1f818a62d9b64edca18cf079d010da3e-brainstorm-historian-writer-contention-approaches.md` — untracked in this repository (conductor delegate spool); carried forward: problem frame, class census, approaches A/B/C/D tradeoffs, recommendation, verified mechanism and lineage dispositions.
- Trigger evidence: maestro observation `0197fd8bd0b59d9be146c84f`; `historian_runs` id 67710; engineering-context `271fcdf741d89f0c0fc2773c.json`.
- Related code: `src/magic_hermes/engine.py`, `src/magic_hermes/cli.py`, `src/magic_hermes/historian_guard.py`, `tests/test_doctor_contract.py`, `tests/test_runtime_integration.py`.
- Related lineage: `da9a080`, `2b70520`, branch `conductor/run-9f3d6bce2fc6`, `docs/plans/2026-11-24-001-fix-magic-context-doctor-closure-confirmation-plan.md` (banked U4).
- Evaluator contract (read-only): `/work/projects/maestro/src/maestro/context.py`.
- Institutional: `docs/solutions/test-failures/ci-battery-historian-readiness-fresh-runners-2026-09-29.md`.
