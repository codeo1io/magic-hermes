"""Store-readability fence: the mode=ro reader class stays bounded.

Re-derived lane-5 fence (its file was lost with the lane-5 worktree). The
maestro evaluator opens the shared context store through a read-only probe
(``mode=ro`` URI, ``timeout=8``, ``PRAGMA query_only=ON``,
``PRAGMA busy_timeout=8000``, fixed query sequence ending at the
``historian_runs`` read — the exact contract in
``/work/projects/maestro/src/maestro/context.py:_ro``) and reports the store
"state unreadable" when that probe fails. This suite pins the reader class
under adversarial lock fixtures: blocked probes must fail bounded (never
hang, never corrupt) with the SQLITE_BUSY family and the expected failing
query; benign stores read clean.

The production store is never touched: fixtures are throwaway
``historian_guard.make_fixture_db`` stores under ``tmp_path``. Holders run
in threads or subprocesses with hard teardown; skip-with-reason (never a
silent pass) covers environments where a holder cannot engage.

Empirical notes baked into the scenario shapes (verified while writing
this fence, plain ``sqlite3`` holders):

* In WAL mode, an EXCLUSIVE-locking-mode holder engages only before the
  reader first participates in the wal-index; afterwards its
  ``BEGIN IMMEDIATE`` receives SQLITE_BUSY after its own busy timeout.
  The mid-scan scenario therefore pins the reader-side contract (next
  statement blocked, bounded, failing query pinned) with a
  rollback-journal ``BEGIN EXCLUSIVE`` holder, which engages between
  statements exactly like the live estate's writer did.
* EXCLUSIVE locking mode keeps the wal-index in private memory, so a
  WAL store under such a holder has no ``-shm`` to go stale. The
  stale-``-shm`` scenario therefore kills a plain WAL writer mid-write.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from magic_hermes.historian_guard import insert_run, make_fixture_db

#: Maestro's probe budget: read-only open with an 8 s busy timeout.
BUSY_TIMEOUT_MS = 8000
#: Wall-clock bound per blocked scenario (busy budget + hard slack).
_SCENARIO_BUDGET_SECONDS = BUSY_TIMEOUT_MS / 1000 + 2.5

#: Fixed query sequence, ending at the maestro historian_runs read.
_PROBE_SEQUENCE = (
    (
        "store_schema",
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'",
    ),
    (
        "historian_runs",
        "SELECT id,status,failure_reason,created_at FROM historian_runs"
        " ORDER BY id DESC LIMIT 20",
    ),
)


def _seed_rows(con: sqlite3.Connection) -> None:
    insert_run(con, session_id="seed-ok", status="succeeded")
    insert_run(
        con,
        session_id="seed-contention",
        status="failed",
        failure_reason="SqliteAcquisitionBusyError: database is locked",
    )


def _wal_fixture(tmp_path: Path) -> Path:
    """Production-shaped WAL store: historian_runs table with seed rows."""

    db_path = make_fixture_db(tmp_path / "context.db")
    con = sqlite3.connect(db_path)
    try:
        con.execute("pragma journal_mode = wal")
        _seed_rows(con)
    finally:
        con.close()
    return db_path


def _rollback_fixture(tmp_path: Path) -> Path:
    """Rollback-journal store for the mid-scan exclusive holder scenario."""

    db_path = make_fixture_db(tmp_path / "context.db")
    con = sqlite3.connect(db_path)
    try:
        con.execute("pragma journal_mode = delete")
        _seed_rows(con)
    finally:
        con.close()
    return db_path


def _probe_reader(
    db_path: Path,
    *,
    before_query=None,
):
    """Replicate maestro's read-only store probe.

    Returns ``(ok, failing_query, elapsed_seconds, error, results)`` where
    ``failing_query`` is the probe sequence name that raised and ``results``
    maps completed query names to their rows.
    """

    started = time.monotonic()
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=8)
    try:
        con.execute("PRAGMA query_only=ON")
        con.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        results: dict[str, object] = {}
        for name, sql in _PROBE_SEQUENCE:
            if before_query is not None:
                before_query(name)
            try:
                results[name] = con.execute(sql).fetchall()
            except sqlite3.Error as error:
                return (False, name, time.monotonic() - started, error, results)
        return (True, None, time.monotonic() - started, None, results)
    finally:
        con.close()


def _is_busy_family(error: BaseException | None) -> bool:
    if error is None:
        return False
    message = str(error).lower()
    return isinstance(error, sqlite3.OperationalError) and (
        "database is locked" in message or "busy" in message
    )


class _ExclusiveHolder:
    """WAL holder: EXCLUSIVE locking mode + open BEGIN IMMEDIATE txn."""

    def __init__(self, db_path: Path):
        self._db_path = db_path
        self.ready = threading.Event()
        self.stop = threading.Event()
        self.error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._hold, name="fence-exclusive-holder", daemon=True
        )

    def _hold(self) -> None:
        con = sqlite3.connect(self._db_path, timeout=5)
        try:
            con.execute("pragma busy_timeout = 5000")
            con.execute("pragma locking_mode = exclusive")
            con.execute("begin immediate")
            con.execute(
                "insert into historian_runs "
                "(session_id, harness, run_kind, status, created_at) "
                "values ('holder', 'pi', 'automatic', 'running', 0)"
            )
            self.ready.set()
            self.stop.wait(30)
            con.rollback()
        except BaseException as error:  # noqa: BLE001 - surfaced via .error
            self.error = error
        finally:
            con.close()

    def engage(self) -> None:
        self._thread.start()
        if not self.ready.wait(10) or self.error is not None:
            self.stop.set()
            self._thread.join(2)
            pytest.skip("EXCLUSIVE lock holder could not engage in this environment")

    def release(self) -> None:
        self.stop.set()
        self._thread.join(5)
        if self._thread.is_alive():
            pytest.fail("holder thread did not release within teardown budget")


class _ExclusiveTxnHolder:
    """Rollback-journal holder: open BEGIN EXCLUSIVE txn mid-scan.

    Engages while the reader is idle between statements (no wal-index in
    rollback mode), then blocks the reader's next statement for the busy
    timeout — the deterministic shape of the live estate's mid-scan
    contention, on the reader side.
    """

    def __init__(self, db_path: Path):
        self._db_path = db_path
        self.ready = threading.Event()
        self.stop = threading.Event()
        self.error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._hold, name="fence-exclusive-txn-holder", daemon=True
        )

    def _hold(self) -> None:
        con = sqlite3.connect(self._db_path, timeout=5)
        try:
            con.execute("pragma busy_timeout = 5000")
            con.execute("begin exclusive")
            con.execute(
                "insert into historian_runs "
                "(session_id, harness, run_kind, status, created_at) "
                "values ('holder', 'pi', 'automatic', 'running', 0)"
            )
            self.ready.set()
            self.stop.wait(30)
            con.rollback()
        except BaseException as error:  # noqa: BLE001 - surfaced via .error
            self.error = error
        finally:
            con.close()

    def engage(self) -> None:
        self._thread.start()
        if not self.ready.wait(10) or self.error is not None:
            self.stop.set()
            self._thread.join(2)
            pytest.skip("EXCLUSIVE txn holder could not engage in this environment")

    def release(self) -> None:
        self.stop.set()
        self._thread.join(5)
        if self._thread.is_alive():
            pytest.fail("holder thread did not release within teardown budget")


def test_exclusive_holder_before_scan_fails_bounded_at_busy_budget(tmp_path):
    db_path = _wal_fixture(tmp_path)
    holder = _ExclusiveHolder(db_path)
    holder.engage()
    try:
        ok, failing_query, elapsed, error, _results = _probe_reader(db_path)
    finally:
        holder.release()

    assert ok is False
    assert _is_busy_family(error), f"expected SQLITE_BUSY family, got {error!r}"
    assert elapsed <= _SCENARIO_BUDGET_SECONDS
    assert elapsed >= 0.5, "reader failed before the busy timeout budget was spent"


def test_holder_engaged_mid_scan_fails_bounded_at_historian_runs(tmp_path):
    db_path = _rollback_fixture(tmp_path)
    holder: _ExclusiveTxnHolder | None = None

    def before_query(name: str) -> None:
        nonlocal holder
        if name == "historian_runs":
            holder = _ExclusiveTxnHolder(db_path)
            holder.engage()

    try:
        ok, failing_query, elapsed, error, results = _probe_reader(
            db_path, before_query=before_query
        )
    finally:
        if holder is not None:
            holder.release()

    assert ok is False
    assert failing_query == "historian_runs"
    assert _is_busy_family(error), f"expected SQLITE_BUSY family, got {error!r}"
    assert "store_schema" in results, "the schema probe completed before the holder"
    assert elapsed <= _SCENARIO_BUDGET_SECONDS


def test_stale_shm_after_writer_kill_reads_clean(tmp_path):
    db_path = _wal_fixture(tmp_path)
    # A plain WAL writer (no EXCLUSIVE locking mode — that keeps the
    # wal-index private and never creates a -shm). Killed mid-write so the
    # -shm goes stale and the reader must recover the wal-index read-only.
    holder_code = (
        "import sqlite3, sys, time\n"
        "con = sqlite3.connect(sys.argv[1], timeout=5)\n"
        "con.execute('pragma busy_timeout = 5000')\n"
        "con.execute('begin immediate')\n"
        "con.execute('insert into historian_runs '\n"
        "  '(session_id, harness, run_kind, status, created_at) '\n"
        "  \"values ('holder', 'pi', 'automatic', 'running', 0)\")\n"
        "print('engaged', flush=True)\n"
        "time.sleep(30)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(db_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        line = proc.stdout.readline() if proc.stdout else ""
        if proc.poll() is not None or line.strip() != "engaged":
            pytest.skip("subprocess writer could not engage in this environment")
        if not Path(f"{db_path}-shm").exists():
            pytest.skip("writer did not create a -shm in this environment")
        proc.kill()
        proc.wait(timeout=5)
    finally:
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()

    if not Path(f"{db_path}-shm").exists():
        pytest.skip("writer did not leave a stale -shm in this environment")

    ok, failing_query, elapsed, error, results = _probe_reader(db_path)

    assert ok is True, f"stale-shm store must read clean, got {error!r}"
    assert failing_query is None
    assert elapsed <= _SCENARIO_BUDGET_SECONDS
    rows = results["historian_runs"]
    assert isinstance(rows, list)
    assert len(rows) == 2  # the seed rows; the killed writer's txn is invisible


def test_grown_wal_store_reads_clean(tmp_path):
    db_path = _wal_fixture(tmp_path)
    con = sqlite3.connect(db_path, timeout=5)
    try:
        con.execute("pragma journal_mode = wal")
        con.execute("pragma wal_autocheckpoint = 0")
        con.execute("begin")
        con.executemany(
            "insert into historian_runs "
            "(session_id, harness, run_kind, status, created_at) "
            "values (?, 'pi', 'automatic', 'succeeded', 0)",
            [(f"grow-{index}",) for index in range(3000)],
        )
        con.commit()
        # Connection stays open through the probe so the WAL stays grown
        # (close would checkpoint it back into the main db file).
        wal_size = Path(f"{db_path}-wal").stat().st_size
        ok, failing_query, elapsed, error, results = _probe_reader(db_path)
        total = con.execute("SELECT COUNT(*) FROM historian_runs").fetchone()[0]
    finally:
        con.close()

    assert wal_size > 0, "fixture did not actually grow the WAL"
    assert ok is True, f"grown-WAL store must read clean, got {error!r}"
    assert failing_query is None
    assert elapsed <= _SCENARIO_BUDGET_SECONDS
    assert total == 3002  # 2 seed rows + 3000 grown rows, committed
    rows = results["historian_runs"]
    assert isinstance(rows, list)
    assert len(rows) == 20  # the probe's LIMIT 20 read served from the WAL


def test_concurrent_writers_reader_never_blocked_beyond_budget(tmp_path):
    db_path = _wal_fixture(tmp_path)
    stop = threading.Event()
    ready = threading.Event()

    def writer() -> None:
        con = sqlite3.connect(db_path, timeout=5)
        try:
            con.execute("pragma busy_timeout = 5000")
            ready.set()
            while not stop.wait(0.005):
                con.execute(
                    "insert into historian_runs "
                    "(session_id, harness, run_kind, status, created_at) "
                    "values ('writer', 'pi', 'automatic', 'succeeded', 0)"
                )
                con.commit()
        finally:
            con.close()

    thread = threading.Thread(target=writer, name="fence-concurrent-writer", daemon=True)
    thread.start()
    try:
        assert ready.wait(10), "writer thread did not start"
        ok, failing_query, elapsed, error, _results = _probe_reader(db_path)
    finally:
        stop.set()
        thread.join(5)
        assert not thread.is_alive(), "writer thread did not stop in teardown"

    assert ok is True, f"reader must complete under concurrent writers: {error!r}"
    assert failing_query is None
    assert elapsed <= _SCENARIO_BUDGET_SECONDS
