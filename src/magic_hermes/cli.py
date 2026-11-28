"""First-class installer and doctor for the magic-hermes plugin.

`magic-hermes install` auto-detects the upstream Magic Context package,
installs or updates it into a Hermes-owned npm root, wires the Hermes
config, and verifies the runtime end to end. `magic-hermes doctor`
reports installation health in the style of the upstream
`@cortexkit/magic-context doctor`. `magic-hermes wire` converges the
Hermes config wiring and records the intent lease — network-free,
idempotent, and fail-loud (non-zero exit on any failure).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .historian_guard import (
    RETIRES_AT_UPSTREAM,
    TRIGGER_NAME,
    GuardError,
    apply_guard,
    guard_status,
    remove_guard,
)
from .provenance import (
    EXPECTED_ORIGIN,
    EXPECTED_REPO_PATH,
    GIT_TIMEOUT_S,
    PROVENANCE_ENV,
    ProvenanceError,
    ProvenanceReport,
    check_state,
    read_state,
    repair,
    same_repo,
)
from .runtime import (
    RuntimeClient,
    _package_version,
    magic_context_package_candidates,
    supported_magic_context_series,
    tested_magic_context_version,
)
from .wiring import (
    PLUGIN_NAME,
    configure_hermes,
    hermes_config_path,
    lease_path,
    load_yaml,
    managed_npm_root,
    write_lease,
)
from .wiring import describe as _wiring_describe

UPSTREAM_PACKAGE = "@cortexkit/pi-magic-context"
# Fast-fail retry budget for the doctor sidecar pair (R2, finding
# c7d63424): a first attempt failing within 15 s looks like the
# transient boot-lock cluster, so it earns exactly one retry after a
# 3 s backoff. 15 + 3 + a fast second boot lock stays well inside
# maestro's 90 s single-shot verdict; a failure slower than 15 s has
# already burned that budget and is reported immediately.
_SIDECAR_FAST_FAIL_S = 15.0
_SIDECAR_RETRY_BACKOFF_S = 3.0
# Wall budget for the whole doctor sidecar pair (U15, finding
# c7d63424): maestro's phase-2 verdict observes the full `magic-hermes
# doctor` process for 90 s, single-shot, no retry.  The retry constants
# above bound only the *retry decision*; this budget caps the total the
# pair (boot + handshake + doctor scan) may spend so a verdict always
# renders inside the observer.  Boot/handshake and doctor-call timeouts
# derive from the remaining budget; exhaustion degrades to a WARN
# naming the offline audit remedy — never a FAIL, never a hang.
# 75 s + 0.25 s render reserve < 90 s; one full fast-fail retry
# cycle (15 s + 3 s) fits inside the budget, not on top of it.
_DOCTOR_WALL_BUDGET_ENV = "MAGIC_CONTEXT_DOCTOR_WALL_BUDGET_S"
_DOCTOR_WALL_BUDGET_S = 75.0
# kept back from the budget so the rendered report (and process
# teardown) still fits after the last sidecar wait fires
_DOCTOR_WALL_RENDER_RESERVE_S = 0.25
# U2 (plan 2026-10-31, Mode 1): margin kept back from the doctor call's
# remaining budget when bounding the sidecar's deferred-bind wait
# (``bind_wait_s``), so the sidecar's degraded response — not a
# Python-side timeout exception — is what renders. Two independent
# belts with the bridge-side deadline derivation (U1): the deferred
# bind can never outrun the verdict budget.
_DOCTOR_BIND_WAIT_MARGIN_S = 2.0
SHARED_DB_RELPATH = (
    Path(".local") / "share" / "cortexkit" / "magic-context" / "context.db"
)

_SEMVER = re.compile(
    r"^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z.-]+)?(?:[+][0-9A-Za-z.-]+)?$"
)


def _semver_tuple(version: str) -> tuple[int, int, int] | None:
    match = _SEMVER.fullmatch(version.strip())
    if match is None:
        return None
    return tuple(int(part) for part in match.groups()[:3])  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# detection helpers
# ---------------------------------------------------------------------------


def discover_installations() -> list[tuple[Path, str | None]]:
    """Return every discoverable upstream package root with its version."""

    found: list[tuple[Path, str | None]] = []
    for candidate in magic_context_package_candidates():
        if (candidate / "package.json").is_file() and (
            candidate / "dist" / "index.js"
        ).is_file():
            found.append((candidate, _package_version(candidate)))
    return found


def npm_latest_version(package: str = UPSTREAM_PACKAGE) -> str | None:
    """Return the npm `latest` dist-tag for the package, or None offline."""

    try:
        result = subprocess.run(
            ["npm", "view", package, "version", "--json"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    payload = json.loads(result.stdout or "null")
    if isinstance(payload, list):
        payload = payload[-1] if payload else None
    version = str(payload or "").strip().strip('"')
    return version if _semver_tuple(version) else None


# ---------------------------------------------------------------------------
# install planning
# ---------------------------------------------------------------------------


@dataclass
class InstallPlan:
    action: str  # "install" | "update" | "reuse" | "hold"
    target_version: str
    effective_root: Path | None
    effective_version: str | None
    notes: list[str] = field(default_factory=list)


def plan_install(
    target_version: str,
    package_root: Path | None = None,
    npm_latest: str | None = None,
) -> InstallPlan:
    """Decide how to reach `target_version` without mutating foreign homes.

    Rules learned from the 2026-09-20 schema-fence incident: never downgrade
    or rewrite npm state owned by other tools' homes (pi / opencode); when a
    change is needed, install the validated version into the Hermes-owned
    root, which sits first in the runtime's candidate order.
    """

    installations = discover_installations()
    effective = None
    if package_root is not None:
        if _package_version(package_root):
            effective = (package_root, _package_version(package_root))
        else:
            raise SystemExit(f"--package-root is not a usable package: {package_root}")
    elif installations:
        effective = installations[0]

    managed_root = (
        managed_npm_root() / "node_modules" / "@cortexkit" / "pi-magic-context"
    )

    if effective is None:
        return InstallPlan(
            action="install",
            target_version=target_version,
            effective_root=None,
            effective_version=None,
            notes=[f"no upstream package found; will install {target_version}"],
        )

    root, version = effective
    current = _semver_tuple(version or "")
    wanted = _semver_tuple(target_version)
    if current is None or wanted is None:
        return InstallPlan(
            action="hold",
            target_version=target_version,
            effective_root=root,
            effective_version=version,
            notes=[f"cannot parse installed version {version!r}; leaving it alone"],
        )

    if root == managed_root.resolve():
        if current == wanted:
            return InstallPlan(
                "reuse", target_version, root, version, ["managed copy already current"]
            )
        return InstallPlan(
            "update", target_version, root, version, ["updating the managed copy"]
        )

    if current == wanted:
        return InstallPlan(
            "reuse",
            target_version,
            root,
            version,
            [f"using existing installation at {root}"],
        )

    if current > wanted:
        note = (
            f"found newer {version} at {root} than this build validates "
            f"({target_version}); installing the validated version into the "
            "Hermes-owned root (foreign homes are never rewritten), which "
            "takes precedence"
        )
    else:
        note = (
            f"found older {version} at {root}; installing {target_version} "
            "into the Hermes-owned root (foreign homes are never rewritten)"
        )
    notes = [note]
    latest_tuple = _semver_tuple(npm_latest) if npm_latest else None
    if latest_tuple and latest_tuple > wanted:
        notes.append(
            f"npm latest is {npm_latest}; run the release pipeline before "
            "adopting it (the shared DB schema fence follows the newest copy)"
        )
    return InstallPlan("update", target_version, root, version, notes)


def run_npm_install(root: Path, version: str) -> None:
    """Create the managed npm root pinned to the exact upstream version."""

    root.mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": "magic-hermes-managed",
        "private": True,
        "description": (
            "Hermes-owned Magic Context install managed by `magic-hermes install`"
        ),
        "dependencies": {UPSTREAM_PACKAGE: version},
    }
    (root / "package.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    command = [
        "npm",
        "install",
        "--prefix",
        str(root),
        "--no-audit",
        "--no-fund",
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=600)
    if result.returncode != 0:
        raise SystemExit(
            "npm install failed in the managed root:\n"
            f"{result.stdout}\n{result.stderr}"
        )


# ---------------------------------------------------------------------------
# doctor checks
# ---------------------------------------------------------------------------


@dataclass
class Check:
    status: str  # "PASS" | "WARN" | "FAIL" | "INFO"
    message: str


class DoctorReport:
    def __init__(self) -> None:
        self.checks: list[Check] = []

    def add(self, status: str, message: str) -> None:
        self.checks.append(Check(status, message))

    @property
    def failed(self) -> int:
        return sum(1 for c in self.checks if c.status == "FAIL")

    @property
    def warned(self) -> int:
        return sum(1 for c in self.checks if c.status == "WARN")

    @property
    def passed(self) -> int:
        return sum(1 for c in self.checks if c.status == "PASS")


def _config_wiring_from_document(document: dict[str, Any]) -> tuple[bool, bool, bool]:
    engine = document.get("context") or {}
    memory = document.get("memory") or {}
    plugins = document.get("plugins") or {}
    enabled = plugins.get("enabled") or []
    return (
        engine.get("engine") == "magic-context",
        memory.get("provider") == "magic_context",
        PLUGIN_NAME in enabled,
    )


def _missing_wiring_labels(
    engine_ok: bool, provider_ok: bool, plugin_ok: bool
) -> list[str]:
    return [
        label
        for label, ok in (
            ("context.engine=magic-context", engine_ok),
            ("memory.provider=magic_context", provider_ok),
            ("plugins.enabled+=magic-hermes", plugin_ok),
        )
        if not ok
    ]


def _config_wiring_row_suffix(config_path: Path) -> str:
    """U6 (plan 2026-10-31, Mode 2): the lease-aware tail of the unwired
    FAIL row.

    Truthful in every variant (W4/R3): the row names lease/convergence
    state, never claims activation, and keeps ``magic-hermes install``
    as the explicit re-wire act. No lease (or an unreadable lease)
    renders today's message byte-for-byte. The state read is fail-open —
    a convergence-module failure can never break the verdict render.
    """

    try:
        state = _wiring_describe(config_path)
    except Exception:
        state = None
    if not state or not state.get("has_lease"):
        return " — run `magic-hermes install`"
    lease = str(state.get("lease_path") or "<wiring lease>")
    if state.get("plugin_enabled") is False:
        # convergence cannot restore its own enablement: when
        # plugins.enabled lost the plugin, the plugin never loads to
        # run convergence — the row must not imply self-repair
        return (
            f" — wiring lease active at {lease}, but plugins.enabled "
            "lost magic-hermes: convergence cannot restore its own "
            "enablement (the plugin never loads to run it); run "
            "`magic-hermes install`"
        )
    classification = state.get("classification")
    if classification == "repairable":
        return (
            f" — wiring lease active at {lease}: convergence pending "
            "(plugin load / hook recheck) or run `magic-hermes install`"
        )
    if classification == "deliberate":
        engine = state.get("engine")
        provider = state.get("provider")
        return (
            f" — wiring lease active at {lease}, but the config holds "
            f"deliberate overrides (context.engine={engine!r}, "
            f"memory.provider={provider!r}); delete the lease to opt "
            "out of convergence, or run `magic-hermes install` to "
            "re-wire explicitly"
        )
    # unknown classification (no YAML lib / unreadable config): the
    # lease is named, but the row claims nothing about repairability
    return (
        f" — wiring lease active at {lease}; run `magic-hermes install` "
        "to re-wire explicitly"
    )


def shared_db_path() -> Path | None:
    override = os.environ.get("MAGIC_CONTEXT_DB_PATH")
    if override:
        return Path(override)
    candidate = Path.home() / SHARED_DB_RELPATH
    return candidate if candidate.exists() else None


def db_schema_lane(db_path: Path) -> int | None:
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = con.execute(
                "select max(version) from schema_migrations"
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return int(row[0]) if row and row[0] is not None else None


def partial_coverage_success_rows_24h(db_path: Path) -> int | None:
    """Count partial-coverage historian success rows in the last 24h.

    A success row with ``unprocessed_from`` inside the chunk is upstream's
    own first-class partial outcome: the pass published a contiguous
    covered prefix and declared the trailing remainder unprocessed — via a
    model-emitted ``<unprocessed_from>`` marker or the bridge's
    uncovered-suffix salvage at the publish boundary, which are
    indistinguishable in telemetry by design. The remainder self-retries
    on the next historian pass (``historianPrepare`` resumes at
    ``lastEnd + 1``). Read-only and fail-open: ``None`` skips the doctor
    line entirely rather than ever touching the health-gate verdict
    (KTD4 — an operator signal, INFO only).
    """
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = con.execute(
                "select count(*) from historian_runs "
                "where status = 'success' "
                "and unprocessed_from is not null "
                "and unprocessed_from <= chunk_end_ordinal "
                "and created_at >= ?",
                (int(time.time() * 1000) - 24 * 60 * 60 * 1000,),
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return int(row[0]) if row else 0


def writer_contention_failure_rows_24h(db_path: Path) -> int | None:
    """Count writer-contention historian failure rows in the last 24h.

    The SQLite writer-acquisition contention family (maestro finding
    d59758598379, writer lane): transient ``SqliteAcquisitionBusyError``
    / ``SQLITE_BUSY`` / ``database is locked`` failures on the shared
    store, recorded as reasoned failed rows. The 24 h trailing count
    keeps chronic contention observable in the doctor while the
    census-gated structural lane is pending. Read-only and fail-open:
    ``None`` renders the unreadable WARN arm and never touches the
    health-gate verdict.
    """
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = con.execute(
                "select count(*) from historian_runs "
                "where status = 'failed' "
                "and (failure_reason like "
                "'exception: SqliteAcquisitionBusyError%' "
                "or failure_reason like '%database is locked%' "
                "or failure_reason like '%code=SQLITE_BUSY%') "
                "and created_at >= ?",
                (int(time.time() * 1000) - 24 * 60 * 60 * 1000,),
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return int(row[0]) if row else 0


# Corroboration windows for the boot-transient WARN lane (finding
# d59758598379), pinned from live store data 2026-11-24: the historian
# legitimately idles for days (observed 14-day inter-row gap p95 3.17 h,
# max 63.4 h) while sessions keep writing other tables, so liveness is a
# multi-table composite with a 24 h window — a host dormant on *every*
# activity table for a day is functionally down and the verdict's teeth
# return. A failed historian row is a real health signal: none has been
# observed in 694 h, so anything fresher than 72 h keeps the verdict
# FAIL.
_DOCTOR_BOOT_TRANSIENT_LIVENESS_S = 24.0 * 60.0 * 60.0
_DOCTOR_BOOT_TRANSIENT_FAILED_ROW_S = 72.0 * 60.0 * 60.0
_DOCTOR_BOOT_TRANSIENT_ACTIVITY_TABLES = (
    "historian_runs",
    "source_contents",
    "message_history_index",
    "session_projects",
    "memories",
    "notes",
    "compartments",
)


def _boot_transient_corroboration(db_path) -> tuple[bool, str]:
    """Fail-closed, read-only evidence that the subsystem is healthy.

    Returns ``(ok, evidence)``. A classified boot-transient sidecar
    failure may flip its FAIL to a WARN only when every component
    corroborates health: the store opens read-only with a readable
    schema lane, no failed historian row inside the failed-row window,
    some activity-table write inside the liveness window, and the
    classification guard present and matching. Unlike the INFO-lane
    helpers' fail-open None, any probe error here means "not
    corroborated" — a gate that cannot see must not absolve (finding
    d59758598379). All connections are ``mode=ro``; the doctor never
    writes.
    """
    if db_path is None:
        return False, "no shared store"
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return False, f"store unreadable: {exc}"
    try:
        now_ms = int(time.time() * 1000)
        lane = con.execute(
            "select max(version) from schema_migrations"
        ).fetchone()
        try:
            pending = int(
                con.execute(
                    "select count(*) from migration_pending"
                ).fetchone()[0]
            )
        except sqlite3.Error:
            pending = 0  # absent table == nothing pending (INFO-lane parity)
        freshest_table = ""
        freshest_ms: int | None = None
        for table in _DOCTOR_BOOT_TRANSIENT_ACTIVITY_TABLES:
            for column in ("created_at", "updated_at"):
                try:
                    value = con.execute(
                        f"select max({column}) from {table}"
                    ).fetchone()[0]
                except sqlite3.Error:
                    # feature-dependent table/column: skip defensively —
                    # a lower-lane store omits tables it never used
                    continue
                if value is not None and (
                    freshest_ms is None or int(value) > freshest_ms
                ):
                    freshest_ms = int(value)
                    freshest_table = f"{table}.{column}"
        try:
            failed_rows = int(
                con.execute(
                    "select count(*) from historian_runs "
                    "where status = 'failed' and created_at >= ?",
                    (
                        now_ms
                        - int(_DOCTOR_BOOT_TRANSIENT_FAILED_ROW_S * 1000),
                    ),
                ).fetchone()[0]
            )
        except sqlite3.Error as exc:
            return False, f"historian_runs unreadable: {exc}"
    except sqlite3.Error as exc:
        return False, f"store unreadable: {exc}"
    finally:
        con.close()
    if lane is None or lane[0] is None:
        return False, "schema lane unreadable"
    if freshest_ms is None:
        return False, "no activity-table writes"
    age_h = (now_ms - freshest_ms) / 3_600_000.0
    if not 0.0 <= age_h * 3600.0 <= _DOCTOR_BOOT_TRANSIENT_LIVENESS_S:
        return False, f"stale liveness ({freshest_table} {age_h:.1f}h old)"
    if failed_rows:
        return False, f"{failed_rows} failed historian row(s) in window"
    guard = guard_status(Path(db_path))
    if guard.error is not None:
        return False, f"guard unreadable: {guard.error}"
    if not guard.present or not guard.matches:
        return False, "guard absent or drifted"
    evidence = (
        f"liveness: {freshest_table} {age_h:.1f}h ago; migration lane "
        f"v{int(lane[0])}, pending {pending}; no failed historian rows "
        f"in {_DOCTOR_BOOT_TRANSIENT_FAILED_ROW_S / 3600.0:g}h; guard active"
    )
    return True, evidence


# Upstream's storage-fence refusal sentence (finding c7d63424): the
# stable user-facing form @cortexkit/pi-magic-context prints when the
# shared store's migration lane exceeds what the running binary
# supports. It is the authoritative source for the store/support lane
# numbers — the typed verdict below never derives them from the store
# or the bundle itself, so a minified bundle or a lane arithmetic
# change upstream cannot desync this match from the refusal it types.
_LANE_SKEW_FENCE_RE = re.compile(
    r"upstream migration lane v([0-9]+) is newer than this binary "
    r"supports \(max v([0-9]+)\)"
)


def _shared_store_lane_skew(failures: list[str]) -> tuple[int, int] | None:
    """Return (store_lane, supported_max) when the fence refused the store.

    Searches every accumulated sidecar failure text — a fence refusal
    repeats in each fast-fail retry, and only one typed row is wanted.
    A sentence split across the retry pair (the first attempt's stderr
    tail cut mid-sentence, the retry beginning exactly where it
    stopped) still types: the per-text wrapper is stripped and the
    pair joined before one final match attempt. No match returns None
    and the caller keeps today's generic sidecar-failure row
    (fail-open: an upstream rewording degrades to the old verdict,
    never to a crash or a masked verdict).
    """

    for text in failures:
        match = _LANE_SKEW_FENCE_RE.search(text)
        if match is not None:
            return int(match.group(1)), int(match.group(2))
    joined = " ".join(
        failure.removeprefix("Magic Context sidecar failed: ")
        for failure in failures
    )
    match = _LANE_SKEW_FENCE_RE.search(joined)
    if match is not None:
        return int(match.group(1)), int(match.group(2))
    return None


# Boot-window resource-exhaustion family (finding d59758598379): the
# sidecar's first boot dies at thread creation under host memory/swap
# pressure before any response is served. Two verified shapes with the
# runtime's own wording, pinned from src/magic_hermes/runtime.py:
# signal death at hello (":659" — a negative status means killed by a
# signal, the uv_thread_create SIGABRT shape), hello timeout before the
# first response (":647"), raw Python thread-start starvation, and the
# spawn OSError EAGAIN (":458"). The substrings are the scope guard:
# only `during hello` exit/timeout shapes match (bind/scan/post-hello
# deaths never do) and a negative status only for the exit shape (a
# positive exit at hello is a clean refusal, not starvation).
_DOCTOR_BOOT_TRANSIENT_SHAPES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("hello-signal-death", ("during hello with status -",)),
    ("hello-timeout", ("during hello; request was not replayed",)),
    ("thread-starvation", ("can't start new thread",)),
    ("spawn-eagain", ("Resource temporarily unavailable", "Errno 11")),
)


def _match_boot_transient_shape(text: str) -> str | None:
    for label, needles in _DOCTOR_BOOT_TRANSIENT_SHAPES:
        if all(needle in text for needle in needles):
            return label
    return None


def _sidecar_boot_transient(failures: list[str]) -> str | None:
    """Return the boot-transient shape label for a sidecar failure set.

    Searches every accumulated sidecar failure text, then the
    wrapper-stripped joined retry pair (a sentence split across the
    fast-fail pair still types), mirroring ``_shared_store_lane_skew``.
    No match returns None and the caller keeps today's generic
    sidecar-failure FAIL (fail-open: an unknown future crash shape
    degrades to the old verdict, never a masked one). Classifying alone
    never changes a verdict — the WARN lane additionally requires the
    fail-closed corroboration gate.
    """
    for text in failures:
        label = _match_boot_transient_shape(text)
        if label is not None:
            return label
    joined = " ".join(
        failure.removeprefix("Magic Context sidecar failed: ")
        for failure in failures
    )
    return _match_boot_transient_shape(joined)


def _doctor_wall_budget_s() -> float:
    """Resolve the doctor's total wall budget (U15, finding c7d63424).

    maestro's phase-2 verdict observes the whole ``magic-hermes doctor``
    process for 90 s, single-shot. This budget caps everything the sidecar
    pair (boot + handshake + scan) may spend so a verdict always renders
    inside that window. An unparseable or non-finite override falls back to
    the default — junk never widens the cap — while a parsed non-positive
    value is honoured as a degenerate (already exhausted) budget: it can
    only narrow, never widen, and still renders a verdict.
    """
    raw = os.environ.get(_DOCTOR_WALL_BUDGET_ENV, "")
    try:
        value = float(raw) if raw.strip() else _DOCTOR_WALL_BUDGET_S
    except ValueError:
        return _DOCTOR_WALL_BUDGET_S
    if value != value or value == float("inf"):  # NaN / +inf would widen
        return _DOCTOR_WALL_BUDGET_S
    return value


def run_doctor(json_output: bool = False, full_integrity: bool = False) -> int:
    report = DoctorReport()
    wall_started = time.monotonic()
    wall_budget_s = _doctor_wall_budget_s()
    tested = tested_magic_context_version()
    series = ".".join(map(str, supported_magic_context_series()))

    node = shutil.which("node")
    if node:
        try:
            version_out = subprocess.run(
                [node, "--version"], capture_output=True, text=True, timeout=15
            )
            node_version = version_out.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            node_version = "unknown"
        report.add("PASS", f"Node {node_version} detected at {node}")
    else:
        report.add("FAIL", "Node.js runtime not found on PATH")

    from importlib import metadata

    try:
        own_version = metadata.version(PLUGIN_NAME)
        report.add("PASS", f"magic-hermes {own_version} is installed")
    except metadata.PackageNotFoundError:
        report.add(
            "INFO", "magic-hermes is running from source (no distribution metadata)"
        )
    except Exception:
        report.add(
            "WARN", "magic-hermes is running from source (no distribution metadata)"
        )

    installations = discover_installations()
    if installations:
        root, version = installations[0]
        where = "Hermes-managed" if managed_npm_root() in root.parents else "external"
        report.add(
            "PASS",
            f"{UPSTREAM_PACKAGE} {version} found at {root} ({where})",
        )
        if len(installations) > 1:
            others = ", ".join(f"{v or '?'} @ {r}" for r, v in installations[1:])
            report.add("INFO", f"Other copies discovered: {others}")
        # The version-drift WARN keys off EVERY discovered copy, not just
        # the primary: the shared store's schema fence follows the newest
        # copy on the machine, wherever it lives (finding c7d63424 — the
        # incident's newer copy sat in a non-default Pi profile the old
        # primary-only check could structurally never see). Parse each
        # copy's version BEFORE comparing (review F1): discovery now
        # reaches arbitrary profile roots whose package.json content we
        # do not control, and a truthy but non-strict-semver version
        # ("v0.46.0", "0.46", "next", a torn write) parses to None —
        # comparing that unguarded raised TypeError and killed the whole
        # doctor render before any row; an unparseable copy is skipped by
        # the comparison and stays visible in the rows above.
        wanted = _semver_tuple(tested)
        newer_copies = []
        for copy_root, copy_version in installations:
            parsed = _semver_tuple(copy_version) if copy_version else None
            if parsed is not None and wanted is not None and parsed > wanted:
                newer_copies.append((copy_root, copy_version))
        if version == tested:
            report.add(
                "PASS",
                f"Upstream version matches the version validated by this build "
                f"(v{tested})",
            )
        elif not newer_copies or not any(
            copy_root == root for copy_root, _ in newer_copies
        ):
            # An off-pin primary keeps its relation to the pin stated even
            # when some OTHER copy is newer and the drift WARN fires
            # (review F2): the WARN names the newer copies, not the
            # primary's own drift. When the primary itself is the newer
            # copy the WARN already names it, so no redundant row.
            report.add(
                "INFO",
                f"Upstream {version} differs from validated v{tested} "
                f"(supported series {series}.x)",
            )
        if newer_copies:
            skew = ", ".join(f"{v} @ {r}" for r, v in newer_copies)
            report.add(
                "WARN",
                f"Upstream copy {skew} is newer than the validated v{tested}; "
                "the shared-DB schema fence follows the newest copy — adopt "
                "the newer series via scripts/next_magic_context_release.py + "
                "scripts/sync_magic_context_release.py (series jumps are "
                "PR-gated), release, then `magic-hermes install`",
            )
    else:
        report.add(
            "FAIL",
            f"No {UPSTREAM_PACKAGE} installation discovered — run "
            "`magic-hermes install`",
        )

    config_path = hermes_config_path()
    if config_path.is_file():
        document = parse_hermes_config(config_path)
        if document is None:
            # No YAML library available (source checkout without ruamel/PyYAML):
            # fall back to a conservative text scan rather than warning.
            wiring = config_wiring_from_text(config_path)
            if wiring == (True, True, True):
                report.add("PASS", f"Hermes config wired at {config_path}")
            elif wiring is None:
                report.add("FAIL", f"Hermes config unreadable at {config_path}")
            else:
                report.add(
                    "FAIL",
                    "Hermes config missing wiring: "
                    + ", ".join(_missing_wiring_labels(*wiring))
                    + _config_wiring_row_suffix(config_path),
                )
        else:
            wiring = _config_wiring_from_document(document)
            if all(wiring):
                report.add("PASS", f"Hermes config wired at {config_path}")
            else:
                report.add(
                    "FAIL",
                    "Hermes config missing wiring: "
                    + ", ".join(_missing_wiring_labels(*wiring))
                    + _config_wiring_row_suffix(config_path),
                )
    else:
        report.add(
            "FAIL", f"Hermes config not found at {config_path} — is Hermes set up?"
        )

    db_path = shared_db_path()
    if db_path:
        report.add("PASS", f"Shared context DB exists at {db_path}")
        lane = db_schema_lane(db_path)
        if lane is not None:
            report.add("INFO", f"Shared DB schema migration lane: v{lane}")
        # Historian classification guard (maestro finding d59758598379):
        # deliberately WARN-only in every bad state — maestro requires
        # doctor to exit 0, and a FAIL here would break that invariant
        # while the guard is merely a workaround (KTD-2).
        guard = guard_status(db_path)
        if guard.error is not None:
            report.add(
                "WARN",
                "Historian classification guard state unreadable: "
                f"{guard.error}",
            )
        elif not guard.present:
            report.add(
                "WARN",
                "Historian classification guard not installed on the shared "
                "store — run `magic-hermes guard apply` to stop benign "
                "historian early-returns being recorded as failed/NULL "
                "(maestro finding d59758598379)",
            )
        elif not guard.matches:
            report.add(
                "WARN",
                "Historian classification guard has drifted from the "
                "canonical DDL — re-run `magic-hermes guard apply` to repair "
                "it",
            )
        elif RETIRES_AT_UPSTREAM is not None:
            report.add(
                "INFO",
                "Historian classification guard active and eligible for "
                f"retirement (upstream fixed in {RETIRES_AT_UPSTREAM}) — "
                "run `magic-hermes guard remove`",
            )
        else:
            report.add(
                "PASS",
                "Historian classification guard active "
                f"({guard.marker_rows_24h} rows reclassified in the last 24h)",
            )
        # Partial-coverage observability (maestro finding d59758598379,
        # R5): count the trailing-24h success rows that published a
        # covered prefix with an unprocessed remainder. INFO only — this
        # is upstream's intended partial-pass outcome, not a degradation
        # of the health gate. A failed read silently skips the line.
        partial_coverage = partial_coverage_success_rows_24h(db_path)
        if partial_coverage is not None:
            report.add(
                "INFO",
                "Historian partial-coverage passes (last 24h): "
                f"{partial_coverage} success row(s) with <unprocessed_from> "
                "— covered prefix published, remainder self-retries next "
                "pass",
            )
        # Writer-contention observability (maestro finding d59758598379,
        # writer lane): the trailing-24h FAILED rows from the SQLite
        # writer-acquisition contention family. WARN when events exist
        # (residual chronic contention while the census-gated structural
        # lane is pending), WARN when the counter itself cannot read the
        # store, INFO at zero — WARN-only by design so the maestro
        # rc/FAIL health gate is untouched (KTD-2 doctrine).
        writer_contention = writer_contention_failure_rows_24h(db_path)
        if writer_contention is None:
            report.add(
                "WARN",
                "Historian writer-contention counter unreadable — shared "
                "store read failed; cannot count the SQLite acquisition-"
                "contention failure family (maestro finding d59758598379, "
                "writer lane)",
            )
        elif writer_contention > 0:
            report.add(
                "WARN",
                "Historian writer-contention failures (last 24h): "
                f"{writer_contention} row(s) from the SQLite writer-"
                "acquisition contention family (SqliteAcquisitionBusyError"
                "/SQLITE_BUSY/'database is locked') — transient and self-"
                "healing; WARN-visible here while the structural "
                "contention lane is pending",
            )
        else:
            report.add(
                "INFO",
                "Historian writer-contention failures (last 24h): 0",
            )
    else:
        report.add(
            "INFO",
            "No shared context DB yet — it is created on first successful "
            "runtime bind",
        )

    # Repository provenance guard (maestro findings 4bc6f3a5b0c1 strict,
    # d59758598379 advisory) — the standing-enforcement policy matrix
    # (KTD1), default-on and context-scoped, resolved exclusively
    # through _provenance_doctor_target() (KTD2), with a TIERED
    # verdict: strict rows — an explicit MAGIC_HERMES_PROVENANCE_REPO
    # pin and the estate-canonical checkout (EXPECTED_REPO_PATH) —
    # FAIL only on security-bearing drift (report.drifted_facets:
    # mangled fetch URL, foreign pushurl, or tracking remote
    # retargeted off origin — the 2026-09-29 class, pushes can be
    # silently sent elsewhere), so the estate's continuous verifier
    # (which polls this command with cwd = the canonical checkout and
    # gates on rc==0 and "FAIL 0" in stdout) escalates retargetable
    # drift within one polling cycle. Same-origin merge-residue
    # (report.advisory_facets, branch_merge_tracking — the git push -u
    # residue behind d59758598379, 2026-10-07) WARNs in EVERY row: the
    # verifier's gate stays green through workflow noise while the
    # WARN still names `magic-hermes provenance --repair`, and the
    # explicit provenance audit keeps exiting 1 until repaired. A
    # same-repo
    # non-canonical checkout — every conductor worktree shares the
    # canonical .git, and https dev clones are legitimate — WARNs
    # advisingly; a CI run states an INFO skip (https clones are the
    # norm there); a foreign checkout stays byte-silent. The
    # dual-signal consequence is intentional and documented: during a
    # STRICT drift window the maestro repo contract AND the doctor-gated
    # context contract fail together, both attributing
    # root_cause_repo=magic-hermes — louder, not ambiguous. In every
    # row the doctor itself never writes: repair is an explicit
    # `magic-hermes provenance --repair` act.
    provenance_target, provenance_strict = _provenance_doctor_target()
    if provenance_target is None:
        if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
            report.add(
                "INFO",
                "Repository provenance check skipped: CI environment "
                "(https clones are legitimate here)",
            )
    else:
        provenance_state = read_state(provenance_target)
        if not provenance_state.repo_readable:
            reason = (
                f" ({provenance_state.error})"
                if provenance_state.error
                else ""
            )
            report.add(
                "WARN",
                "Repository provenance check skipped: "
                f"{provenance_target} is not a readable git repo{reason}",
            )
        else:
            provenance = check_state(provenance_state)
            if provenance.healthy:
                report.add(
                    "PASS",
                    "Repository provenance verified "
                    f"({provenance.summary()})",
                )
            else:
                # tiered severity (d59758598379): only drifted_facets —
                # the retargetable, security-bearing class — FAIL a
                # strict row; advisory-only residue WARNs every row so
                # the rc==0/"FAIL 0" gate rides through benign residue
                report.add(
                    "FAIL"
                    if (provenance_strict and provenance.drifted_facets)
                    else "WARN",
                    "Repository provenance drift — "
                    f"{provenance.summary()}; run `magic-hermes provenance "
                    f"--repair` to restore the pinned origin "
                    f"{EXPECTED_ORIGIN}",
                )

    handshake: dict[str, Any] | None = None
    bridge: dict[str, Any] | None = None
    if node and installations:
        # R2 (finding c7d63424): the sidecar pair gets exactly one retry,
        # and only when the first failure was fast. A transient boot lock
        # (the 5x rc=124 cluster) clears within the fast-fail budget; a
        # slow failure already burned maestro's 90 s verdict and retrying
        # it cannot fit. A retry that succeeds is healthy — the transient
        # failure does not degrade the verdict's truth.
        sidecar_failures: list[str] = []
        sidecar_healthy = False
        wall_exhausted = False
        retried = False
        while True:
            remaining = (
                wall_budget_s
                - (time.monotonic() - wall_started)
                - _DOCTOR_WALL_RENDER_RESERVE_S
            )
            if remaining <= 0.0:
                # nothing left to give an attempt: degrade instead of
                # booting a pair that cannot fit inside the observer
                wall_exhausted = True
                break
            attempt_started = time.monotonic()
            # U15: the boot/handshake cap follows the remaining budget
            # down instead of the bare 60 s constant
            handshake_timeout = min(60.0, remaining)
            try:
                # U2 (Mode 1): the doctor spawns its sidecar in
                # deferred-bind mode — hello answers before the
                # shared-store bind resolves, and the bounded bind wait
                # rides the doctor call params. Session traffic never
                # sets the flag (R5).
                with RuntimeClient(
                    timeout=handshake_timeout,
                    extra_env={"MAGIC_HERMES_DEFER_BIND": "1"},
                ) as client:
                    handshake = client.call("hello", timeout=handshake_timeout)
                    # quick_check scans the entire shared DB; the sidecar bounds
                    # that scan by default (size/contention gates in the
                    # bridge's runtimeDoctor), and --full-integrity forces the
                    # full scan for manual audits.
                    doctor_budget = (
                        wall_budget_s
                        - (time.monotonic() - wall_started)
                        - _DOCTOR_WALL_RENDER_RESERVE_S
                    )
                    if doctor_budget <= 0.0:
                        wall_exhausted = True
                        break
                    bridge = client.call(
                        "doctor",
                        {
                            "full_integrity": full_integrity,
                            # The bind wait derives from the SAME cap as
                            # the call timeout below (min(300.0,
                            # doctor_budget)): at raised wall budgets
                            # (>302 s — the degraded-scan WARN row's own
                            # remedy) the sidecar's degraded response must
                            # still precede the Python timeout, or the
                            # honest skipped:bind-contention WARN inverts
                            # into a "Runtime timed out" FAIL (d-m1cli).
                            "bind_wait_s": max(
                                0.0,
                                min(300.0, doctor_budget)
                                - _DOCTOR_BIND_WAIT_MARGIN_S,
                            ),
                        },
                        timeout=min(300.0, doctor_budget),
                    )
                sidecar_healthy = True
                break
            except Exception as exc:
                spent = time.monotonic() - wall_started
                if spent + _DOCTOR_WALL_RENDER_RESERVE_S >= wall_budget_s:
                    # the doctor's own budget is gone: render the verdict we
                    # have rather than mint a FAIL — maestro's observer would
                    # kill a longer wait before any verdict could print
                    wall_exhausted = True
                    break
                sidecar_failures.append(f"Magic Context sidecar failed: {exc}")
                elapsed = time.monotonic() - attempt_started
                if retried or elapsed > _SIDECAR_FAST_FAIL_S:
                    break
                retried = True
                time.sleep(_SIDECAR_RETRY_BACKOFF_S)
        if wall_exhausted:
            spent = time.monotonic() - wall_started
            where = str(db_path) if db_path else "<shared-store>"
            report.add(
                "WARN",
                "Shared DB integrity scan skipped in doctor budget "
                f"(wall-budget exhausted after {spent:.2f}s of "
                f"{wall_budget_s:g}s, render reserve "
                f"{_DOCTOR_WALL_RENDER_RESERVE_S:g}s); run an offline audit: "
                f"sqlite3 {where} 'PRAGMA quick_check;', or raise "
                f"{_DOCTOR_WALL_BUDGET_ENV} and re-run "
                "'magic-hermes doctor --full-integrity'",
            )
        elif not sidecar_healthy:
            # Typed lane-skew verdict (finding c7d63424): when upstream's
            # storage fence refused the shared store, the generic
            # sidecar-failure row hides the actionable cause. The typed
            # row REPLACES it (exactly one FAIL either way, D5), quotes
            # the fence's own numbers, and names the sanctioned adoption
            # path — never a write: repair is an explicit operator act.
            # The underlying refusal text stays quoted for evidence.
            skew = _shared_store_lane_skew(sidecar_failures)
            if skew is not None:
                store_lane, supported_max = skew
                if len(sidecar_failures) == 2:
                    underlying = (
                        f"{sidecar_failures[0]} (fast-fail retry) "
                        f"{sidecar_failures[1]}"
                    )
                else:
                    underlying = sidecar_failures[0]
                report.add(
                    "FAIL",
                    "Magic Context shared-store lane skew: the shared store "
                    f"is on migration lane v{store_lane}, newer than the "
                    "validated @cortexkit/pi-magic-context supports (max "
                    f"v{supported_max}) — a newer copy on this machine "
                    "migrated the store (see the Other copies / "
                    "version-drift rows); adopt the newer series via "
                    "scripts/next_magic_context_release.py + "
                    "scripts/sync_magic_context_release.py (series jumps "
                    "are PR-gated), release, then run `magic-hermes "
                    f"install`. Underlying failure: {underlying}",
                )
            else:
                # Boot-transient severity lane (finding d59758598379): a
                # classified boot-window resource-exhaustion crash whose
                # store corroborates health renders one auditable WARN —
                # the fresh probe boot died, not the subsystem — keeping
                # rc==0 and "FAIL 0" for maestro's verdict, exactly like
                # the wall-budget and bind-contention lanes. Anything
                # else (unclassified shape, gate miss, probe error) falls
                # through to today's generic FAIL verbatim: classify
                # then corroborate, never classify alone.
                transient = _sidecar_boot_transient(sidecar_failures)
                corroborated, evidence = (
                    _boot_transient_corroboration(db_path)
                    if transient is not None
                    else (False, "")
                )
                if transient is not None and corroborated:
                    if len(sidecar_failures) == 2:
                        underlying = (
                            f"{sidecar_failures[0]} (fast-fail retry) "
                            f"{sidecar_failures[1]}"
                        )
                    else:
                        underlying = sidecar_failures[0]
                    report.add(
                        "WARN",
                        "Magic Context sidecar boot transient "
                        f"({transient}) corroborated healthy ({evidence}) "
                        "— the fresh sidecar boot died at thread creation "
                        "under host resource pressure before its first "
                        "response while the shared store stayed live; "
                        "re-run the doctor once pressure relents. "
                        f"Underlying failure: {underlying}",
                    )
                elif len(sidecar_failures) == 2:
                    report.add(
                        "FAIL",
                        f"{sidecar_failures[0]} (fast-fail retry) "
                        f"{sidecar_failures[1]}",
                    )
                else:
                    report.add("FAIL", sidecar_failures[0])
        if isinstance(bridge, dict):
            health = str(bridge.get("database_health", "unknown"))
            if health == "ok":
                report.add("PASS", "Sidecar opened the shared DB (quick_check ok)")
            elif health.startswith("error:"):
                report.add("FAIL", f"Shared DB health: {health}")
            elif health.startswith("skipped:"):
                # Honest degradation (maestro finding c7d63424): a bounded
                # scan that did not run is evidence about the budget, not
                # about corruption — WARN, never FAIL, and name the way to
                # get the full audit. maestro's verdict requires rc==0 plus
                # "FAIL 0" in stdout; a WARN keeps both.
                reason = health.partition(":")[2]
                where = str(db_path) if db_path else "<shared-store>"
                # U16c (R6, run 589cf794): the wording follows the probe
                # outcome — the probe-error lane must not claim that probe
                # reads succeeded; every probe-success skip lane keeps the
                # truthful claim.
                # U2 (plan 2026-10-31, Mode 1): the bind-contention lane
                # is the third shape — the deferred shared-store bind
                # never landed inside the doctor's wait budget, so the
                # row must claim neither an opened store nor any probe
                # read; the reason text quotes the waited/budget numbers.
                if reason.startswith("bind-contention"):
                    probe_claim = (
                        "the deferred shared-store bind never landed "
                        "inside the doctor's wait budget, so the store "
                        "was not opened and no probe reads ran"
                    )
                elif reason.startswith("probe-error"):
                    probe_claim = "the store opened but the probe read failed"
                else:
                    probe_claim = (
                        "the store opened and probe reads succeeded"
                    )
                report.add(
                    "WARN",
                    "Shared DB integrity scan skipped in doctor budget "
                    f"({reason}); {probe_claim}, but deep integrity is "
                    "unverified — run an offline audit: sqlite3 "
                    f"{where} 'PRAGMA quick_check;', or "
                    "`magic-hermes doctor --full-integrity`",
                )
            else:
                report.add("WARN", f"Shared DB health reported as {health!r}")
            if bridge.get("core_symbols_ready"):
                series_value = bridge.get("supported_series")
                report.add(
                    "PASS",
                    f"Upstream core symbols present (series {series_value})",
                )
            else:
                report.add(
                    "FAIL",
                    "Upstream is missing core symbols: "
                    + ", ".join(bridge.get("missing_core_symbols") or []),
                )
        if isinstance(handshake, dict):
            # U2 (Mode 1): hello reports the deferred-bind state
            # additively; an old sidecar without the field keeps today's
            # row wording byte-for-byte.
            bind_state = handshake.get("bind_state")
            bind_suffix = (
                f", bind={bind_state}" if bind_state is not None else ""
            )
            report.add(
                "PASS",
                f"Sidecar handshake ok (harness={handshake.get('harness')}, "
                f"v{handshake.get('package_version')}{bind_suffix})",
            )

    if json_output:
        payload: dict[str, Any] = {
            "checks": [c.__dict__ for c in report.checks],
            "summary": {
                "pass": report.passed,
                "warn": report.warned,
                "fail": report.failed,
            },
        }
        if isinstance(bridge, dict):
            # Additive scan-evidence fields from the sidecar (absent on
            # sidecars without the bounded-scan rider; the deferred-bind
            # fields ride the same additive contract).
            for key in (
                "scan_mode",
                "store_bytes",
                "probe_ms",
                "bind_state",
                "bind_waited_ms",
                "bind_budget_ms",
            ):
                if key in bridge:
                    payload[key] = bridge[key]
        print(json.dumps(payload, indent=2))
    else:
        print("┌  magic-hermes doctor")
        for check in report.checks:
            print(f"│\n◆  {check.status} {check.message}")
        print(
            f"│\n│  Summary: PASS {report.passed} / WARN {report.warned} "
            f"/ FAIL {report.failed}\n│"
        )
        print("└  Doctor complete")
    return 1 if report.failed else 0


# ---------------------------------------------------------------------------
# guard command
# ---------------------------------------------------------------------------


def run_guard(action: str) -> int:
    """Manage the shared-store historian classification guard.

    ``apply`` is fail-loud: it exits 1 when the store is missing, when the
    guard refuses the store, or when the post-apply semantic verification
    fails, so deploy scripts never mistake a silent no-op for coverage.
    ``remove`` and ``status`` are informational/idempotent and exit 0.
    """

    db_path = shared_db_path()
    if db_path is None:
        if action == "apply":
            print(
                "No shared context store found — it is created on first "
                "successful runtime bind; set MAGIC_CONTEXT_DB_PATH to "
 "target a specific store",
                file=sys.stderr,
            )
            return 1
        print("No shared context store found — guard not present")
        return 0

    if action == "apply":
        print("┌  magic-hermes guard apply")
        print(f"│  store: {db_path}")
        print(f"│  trigger: {TRIGGER_NAME}")
        prior = guard_status(db_path)
        try:
            result = apply_guard(db_path)
        except GuardError as exc:
            print(f"└  guard apply failed: {exc}", file=sys.stderr)
            return 1
        if result.repaired:
            print("│  existing trigger drifted from the canonical DDL — dropped "
                  "and re-created")
        elif prior.present:
            print("│  already installed and matching the canonical DDL — no-op")
        else:
            print("│  trigger installed")
        if result.verification_failures:
            for failure in result.verification_failures:
                print(f"│  semantic verification FAILED: {failure}", file=sys.stderr)
            print("└  guard applied but verification failed")
            return 1
        print("│  semantic verification on a throwaway fixture store: ok")
        print("└  guard apply complete")
        return 0

    if action == "remove":
        removed = remove_guard(db_path)
        if removed:
            print(f"Historian classification guard {TRIGGER_NAME} removed "
                  f"from {db_path}")
        else:
            print(f"No {TRIGGER_NAME} trigger present at {db_path} — "
                  "nothing to remove")
        return 0

    status = guard_status(db_path)
    print("┌  magic-hermes guard status")
    print(f"│  store: {db_path}")
    if status.error is not None:
        print(f"│  guard state unreadable: {status.error}")
    elif not status.present:
        print("│  trigger: not installed — run `magic-hermes guard apply`")
    else:
        state = (
            "matches canonical DDL"
            if status.matches
            else "DRIFTED from canonical DDL"
        )
        print(f"│  trigger {TRIGGER_NAME}: present, {state}")
        print(f"│  rows reclassified in the last 24h: {status.marker_rows_24h}")
        if RETIRES_AT_UPSTREAM is not None:
            print(f"│  eligible for retirement (upstream fixed in "
                  f"{RETIRES_AT_UPSTREAM})")
    print("└  guard status complete")
    return 0


# ---------------------------------------------------------------------------
# provenance command
# ---------------------------------------------------------------------------


def _provenance_default_repo() -> Path:
    """The repository containing CWD (``git rev-parse --show-toplevel``).

    Outside any repository this falls back to CWD itself, so ``read_state``
    reports "not a readable git repository" and the command exits 1 with
    that actionable message instead of a git traceback.
    """
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return Path.cwd()
    root = proc.stdout.strip()
    return Path(root) if proc.returncode == 0 and root else Path.cwd()


def _provenance_doctor_target() -> tuple[Path | None, bool]:
    """Resolve ``doctor``'s provenance row (the KTD1 policy matrix).

    Returns ``(target, strict)``. Precedence: an explicit env pin — the
    strictest row, FAIL on strict drift — then a CI skip (https clones are
    legitimate there), then the estate-canonical checkout (strict —
    the escalation lane the estate's continuous verifier exercises,
    resolving doctor at ``EXPECTED_REPO_PATH``), then a same-repo
    non-canonical checkout (advisory), else silent. ``run_doctor``
    consumes ONLY this seam; no other code path may resolve a
    provenance target.
    """

    pinned = os.environ.get(PROVENANCE_ENV)
    if pinned:
        return Path(pinned).expanduser(), True
    if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
        return None, False
    root = _provenance_default_repo()
    if root == EXPECTED_REPO_PATH:
        return root, True
    state = read_state(root)
    if (
        state.repo_readable
        and state.fetch_url
        and same_repo(state.fetch_url, EXPECTED_ORIGIN)
    ):
        return root, False
    return None, False


def _provenance_facet_lines(report: ProvenanceReport) -> list[str]:
    """One facet per line: ``ok`` / ``DRIFT`` (detached HEAD is INFO)."""

    facets: list[tuple[str, str]] = [
        ("repo_readable", "ok" if report.repo_readable else "DRIFT")
    ]
    if report.repo_readable:
        facets.append(("origin_match", "ok" if report.origin_match else "DRIFT"))
        facets.append(
            ("pushurl_same_repo", "ok" if report.pushurl_same_repo else "DRIFT")
        )
        if report.branch_tracking is None:
            facets.append(("branch_tracking", "n/a — detached HEAD (INFO)"))
        else:
            facets.append(
                ("branch_tracking", "ok" if report.branch_tracking else "DRIFT")
            )
    return [f"facet {name}: {state}" for name, state in facets]


def _render_provenance_header(report: ProvenanceReport) -> None:
    """Box-drawing report header, in the style of ``run_guard``."""

    print("┌  magic-hermes provenance")
    print(f"│  repo: {report.repo}")
    print(f"│  expected fetch: {report.expected}")
    print(f"│  actual fetch:   {report.fetch_url or '<no origin remote>'}")
    print(f"│  push url:       {report.push_url or 'same as fetch'}")
    for line in _provenance_facet_lines(report):
        print(f"│  {line}")


def _provenance_payload(
    report: ProvenanceReport, writes: list[str], error: str | None = None
) -> dict[str, Any]:
    """Machine-readable report: healthy / facets / repair (plan U2)."""

    payload: dict[str, Any] = {
        "repo": str(report.repo),
        "expected": report.expected,
        "fetch_url": report.fetch_url,
        "push_url": report.push_url,
        "branch": report.branch,
        "healthy": report.healthy,
        "drifted_facets": report.drifted_facets,
        "advisory_facets": report.advisory_facets,
        "facets": {
            "repo_readable": report.repo_readable,
            "origin_match": report.origin_match,
            "pushurl_same_repo": report.pushurl_same_repo,
            "branch_tracking": report.branch_tracking,
        },
        "summary": report.summary(),
        "repair": writes,
    }
    if error is not None:
        payload["error"] = error
    return payload


def run_provenance(
    path: Path | None = None,
    repair_requested: bool = False,
    push_url: str | None = None,
    json_output: bool = False,
) -> int:
    """Check — and with ``--repair``, explicitly restore — the pinned origin.

    Check-only is read-only local git plumbing: exit 0 when healthy, 1
    when drifted or when the path is not a readable repository — fail-loud
    like ``guard apply`` so deploy scripts never mistake drift for
    coverage. ``--repair`` prints each write, re-checks, and exits 0 only
    when the repository is healthy afterwards; refusals (foreign
    repository, no origin, unreadable path) exit 1 with an actionable
    message and perform zero writes. ``--json`` keeps stdout one parseable
    object; human errors go to stderr.
    """

    repo = Path(path).expanduser() if path is not None else _provenance_default_repo()

    if push_url is not None and not repair_requested:
        message = (
            "--push-url writes remote.origin.pushurl, so it applies only "
            "together with --repair; refusing an unflagged write"
        )
        if json_output:
            print(
                json.dumps(
                    {
                        "healthy": False,
                        "facets": {},
                        "repair": [],
                        "error": message,
                    },
                    indent=2,
                )
            )
        else:
            print(message, file=sys.stderr)
        return 1

    state = read_state(repo)
    report = check_state(state)

    writes: list[str] = []
    if repair_requested:
        try:
            writes = repair(repo, state=state, push_url=push_url).writes
        except ProvenanceError as exc:
            if json_output:
                print(
                    json.dumps(
                        _provenance_payload(report, writes=[], error=str(exc)),
                        indent=2,
                    )
                )
            else:
                _render_provenance_header(report)
                print(f"└  repair refused: {exc}", file=sys.stderr)
            return 1
        # re-check from disk: exit 0 only when the repository is healthy
        # after the repair, never on the repair's own say-so
        report = check_state(read_state(repo))

    if json_output:
        print(json.dumps(_provenance_payload(report, writes=writes), indent=2))
    else:
        _render_provenance_header(report)
        if repair_requested:
            for write in writes:
                print(f"│  repair: {write}")
            if not writes:
                print("│  repair: nothing to write — already at the pin")
        if report.healthy:
            print(
                "└  provenance verified"
                + (" after repair" if repair_requested else "")
            )
        else:
            # tier-aware tail (D4 wording): strict facets first, the
            # advisory tier named in parentheses — the explicit audit
            # fails on BOTH tiers, so the repair advice always prints
            strict_facets = ", ".join(report.drifted_facets)
            advisory_facets = ", ".join(report.advisory_facets)
            if strict_facets and advisory_facets:
                facets = f"{strict_facets} (advisory: {advisory_facets})"
            elif advisory_facets:
                facets = f"{advisory_facets} (advisory)"
            else:
                facets = strict_facets
            print(
                "└  provenance drift in "
                f"{facets} — run `magic-hermes "
                "provenance --repair` to restore the pinned origin "
                f"{EXPECTED_ORIGIN}"
            )
    return 0 if report.healthy else 1


# ---------------------------------------------------------------------------
# install command
# ---------------------------------------------------------------------------


def parse_hermes_config(path: Path) -> dict[str, Any] | None:
    """Parse the Hermes config, returning None when no YAML lib is present.

    Doctor treats None as "cannot structurally parse" and falls back to a
    conservative text scan; install hard-fails on the same condition because
    it must rewrite the file.
    """

    try:
        document, _ = load_yaml(path)
    except ImportError:
        return None
    return document if isinstance(document, dict) else None


def config_wiring_from_text(path: Path) -> tuple[bool, bool, bool] | None:
    """Scan config text for the three wiring keys without a YAML parser.

    Handles the common shapes (nested key under a section, list item under
    plugins.enabled). Returns None when the file cannot be read.
    """

    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None

    def section_value(section: str, key: str) -> str | None:
        pattern = re.compile(
            rf"^\s*{re.escape(section)}\s*:\s*\n((?:[ \t]+.*\n?)*)", re.MULTILINE
        )
        block = pattern.search(text)
        if block is None:
            return None
        for line in block.group(1).splitlines():
            match = re.match(rf"^\s+{re.escape(key)}\s*:\s*['\"]?([^'\"\n#]+)", line)
            if match:
                return match.group(1).strip()
        return None

    engine = section_value("context", "engine")
    provider = section_value("memory", "provider")
    plugin_line = re.compile(r"^\s*-\s*['\"]?magic-hermes['\"]?\s*$")
    in_plugins = any(plugin_line.match(line) for line in text.splitlines())
    return (
        engine == "magic-context",
        provider == "magic_context",
        in_plugins,
    )


def run_install(
    version: str | None = None,
    package_root: Path | None = None,
    dry_run: bool = False,
    skip_config: bool = False,
) -> int:
    target = version or tested_magic_context_version()
    latest = npm_latest_version()
    plan = plan_install(target, package_root=package_root, npm_latest=latest)
    print(f"┌  magic-hermes install (target {UPSTREAM_PACKAGE}@{target})")
    for note in plan.notes:
        print(f"│  {note}")
    if latest:
        print(f"│  npm latest: {latest}")
    else:
        print("│  npm latest: unknown (offline or npm unavailable)")

    if dry_run:
        print(f"│\n│  Dry run — action: {plan.action}")
        print("└  install (dry run)")
        return 0

    if plan.action in {"install", "update"} and package_root is None:
        root = managed_npm_root()
        if root.exists() and not any(root.glob("node_modules")):
            pass  # fresh root, nothing to preserve
        run_npm_install(root, target)
        installed = (
            root / "node_modules" / "@cortexkit" / "pi-magic-context"
        )
        got = _package_version(installed)
        if got != target:
            print(f"│  npm installed {got!r}, expected {target!r}", file=sys.stderr)
            return 1
        print(f"│  installed {UPSTREAM_PACKAGE}@{got} into {root}")

    if not skip_config:
        changed = configure_hermes()
        if changed:
            print(f"│  Hermes config updated: {', '.join(changed)} (backup written)")
        else:
            print("│  Hermes config already wired")
        # U6 (plan 2026-10-31, Mode 2): record operator intent as the
        # wiring lease — the write authorization convergence runs under.
        # --skip-config never reaches this block, so it arms nothing.
        # An unrecordable lease (read-only data root, a concurrent
        # install racing the tmp name) must not abort install mid-flow
        # (d-cor3): the config is already wired and announced, so the
        # flow continues with a warning — convergence simply stays inert
        # until a later install records the lease.
        try:
            lease = write_lease()
        except OSError as exc:
            print(
                f"│  WARNING: wiring lease could not be recorded at "
                f"{lease_path()}: {exc}",
                file=sys.stderr,
            )
            print(
                "│  convergence stays inert until a later install records "
                "the lease",
                file=sys.stderr,
            )
        else:
            print(f"│  wiring lease recorded: {lease}")

    # End-to-end verification: the sidecar must boot and open the shared DB.
    try:
        with RuntimeClient(timeout=90) as client:
            hello = client.call("hello", timeout=90)
            print(
                f"│  verified sidecar: {UPSTREAM_PACKAGE} "
                f"v{hello.get('package_version')} (harness={hello.get('harness')})"
            )
    except Exception as exc:
        print(f"│  sidecar verification FAILED: {exc}", file=sys.stderr)
        print("└  install failed verification")
        return 1

    print("│")
    print("│  Restart Hermes (gateway or CLI) to activate the plugin.")
    print("└  install complete")
    return 0


def run_wire() -> int:
    """Converge the Hermes config wiring and record the intent lease.

    Unit 1 (plan 2026-11-01, run ef749c7e329e): the network-free
    convergence verb — exactly ``configure_hermes()`` + ``write_lease()``,
    no npm planning, no sidecar boot, idempotent. Unlike ``install`` —
    whose primary job is the npm package, so an unrecordable lease only
    warns and the flow continues (d-cor3) — wire's primary job IS the
    config + lease, so an OSError exits 1 loudly: a silent lease miss is
    exactly the drift class the lease exists to close (maestro
    c7d63424). The release lane's deploy step composes this command.
    """

    print("┌  magic-hermes wire")
    try:
        changed = configure_hermes()
        if changed:
            print(
                f"│  Hermes config updated: {', '.join(changed)} "
                "(backup written)"
            )
        else:
            print("│  Hermes config already wired")
        lease = write_lease()
    except OSError as exc:
        print(f"└  wire FAILED: {exc}", file=sys.stderr)
        print(
            "│  the config/lease state on disk may be partially "
            "converged — fix the cause and re-run `magic-hermes wire`",
            file=sys.stderr,
        )
        return 1
    print(f"│  wiring lease recorded: {lease}")
    print("└  wire complete")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="magic-hermes",
        description="Installer and doctor for the Hermes Magic Context plugin",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    install = sub.add_parser(
        "install",
        help="install/update Magic Context, wire Hermes config, and record "
        "the wiring-intent lease (delete "
        "~/.local/share/magic-hermes/wiring-lease.json to opt out of "
        "convergence)",
    )
    install.add_argument("--version", help="upstream version to install")
    install.add_argument(
        "--package-root",
        type=Path,
        help="use an existing package root instead of managing npm",
    )
    install.add_argument(
        "--dry-run", action="store_true", help="show the plan without changing anything"
    )
    install.add_argument(
        "--skip-config",
        action="store_true",
        help="leave Hermes config untouched and record no wiring lease",
    )

    sub.add_parser(
        "wire",
        help="converge Hermes config wiring and record the intent lease "
        "(network-free, idempotent; non-zero exit on any failure)",
    )

    doctor = sub.add_parser("doctor", help="check installation health")
    doctor.add_argument("--json", action="store_true", help="machine-readable output")
    doctor.add_argument(
        "--full-integrity",
        action="store_true",
        help="force the full-store PRAGMA quick_check even when the "
        "sidecar's size/contention gates would skip it (may take minutes "
        "on a large store)",
    )

    guard = sub.add_parser(
        "guard",
        help="manage the historian classification guard on the shared store",
    )
    guard.add_argument(
        "action",
        choices=("apply", "remove", "status"),
        help="apply: install/repair (fail-loud); remove: retire; "
        "status: read-only state",
    )

    db = sub.add_parser(
        "db",
        help="shared-store migration toolkit (status / blockers / migrate)",
    )
    db.add_argument(
        "db_action",
        choices=("status", "blockers", "migrate"),
        help="status: read-only fence + holder report; blockers: live "
        "holders with build attribution; migrate: drive the sanctioned "
        "upstream migration (openDatabase) with drain support",
    )
    db.add_argument("--json", action="store_true", help="machine-readable output")
    db.add_argument(
        "--wait",
        type=float,
        default=None,
        metavar="SECONDS",
        help="migrate: keep retrying until the fence is satisfied or the "
        "budget expires (default: single attempt)",
    )
    db.add_argument(
        "--kill-blockers",
        action="store_true",
        help="migrate: SIGTERM/SIGKILL blocking old-build holders between "
        "attempts (never unclassifiable PIDs; bridges respawn lazily)",
    )

    provenance = sub.add_parser(
        "provenance",
        help="check/repair the canonical git origin (provenance guard)",
    )
    provenance.add_argument(
        "--path",
        type=Path,
        default=None,
        help="repository to inspect (default: the repository containing "
        "the current directory)",
    )
    provenance.add_argument(
        "--repair",
        action="store_true",
        help="restore a drifted origin: rewrite the fetch URL to the pin, "
        "carry the old URL to remote.origin.pushurl, fix branch tracking "
        "(idempotent; refuses foreign repositories)",
    )
    provenance.add_argument(
        "--push-url",
        default=None,
        help="explicit remote.origin.pushurl to set with --repair "
        "(same repository only)",
    )
    provenance.add_argument(
        "--json",
        action="store_true",
        help="machine-readable report + repair log",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "install":
        return run_install(
            version=args.version,
            package_root=args.package_root,
            dry_run=args.dry_run,
            skip_config=args.skip_config,
        )
    if args.command == "wire":
        return run_wire()
    if args.command == "guard":
        return run_guard(action=args.action)
    if args.command == "db":
        from .db_toolkit import main_db

        return main_db(
            [
                args.db_action,
                *(["--json"] if args.json else []),
                *(["--wait", str(args.wait)] if args.wait is not None else []),
                *(["--kill-blockers"] if args.kill_blockers else []),
            ]
        )
    if args.command == "provenance":
        return run_provenance(
            path=args.path,
            repair_requested=args.repair,
            push_url=args.push_url,
            json_output=args.json,
        )
    return run_doctor(json_output=args.json, full_integrity=args.full_integrity)


if __name__ == "__main__":
    raise SystemExit(main())
