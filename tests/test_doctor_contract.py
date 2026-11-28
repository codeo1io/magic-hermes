"""Contract and honesty invariants for `magic-hermes doctor` (R3).

Maestro's phase-2 verdict (maestro phase2.py) is a single-shot
``rc == 0 and "FAIL 0" in stdout`` within a 90s budget, with no retry.
These tests pin the invariants that keep the doctor honest under that
contract (finding c7d63424, plan units U5/U7):

- a degraded (``skipped:``) integrity scan is a WARN, never a FAIL, names
  the gate that tripped with its numbers, and points at the offline audit
  command (R1 honesty);
- no FAIL-status message may contain the literal substring ``FAIL 0`` —
  the verdict greps stdout, so such a message would masquerade as a pass;
- a real quick_check keeps its PASS wording;
- ``--json`` carries the sidecar's additive scan fields and its summary
  counts stay consistent with the text summary;
- the ``--full-integrity`` override reaches the sidecar verbatim (RQ7);
- the fast-fail retry constants stay inside maestro's budget (R2).

The Node sidecar is never spawned here: RuntimeClient is patched, and the
doctor report shapes mirror what bridge/runtime.mjs ``runtimeDoctor``
returns once the bounded-scan rider is active:
``skipped:store-size <bytes> > <gate>``, ``skipped:probe-ms <ms> > <gate>``,
``skipped:probe-error <message>``, with ``scan_mode`` ``full``/``metadata``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

from magic_hermes import cli


def make_package(root: Path, version: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(
        json.dumps({"name": "@cortexkit/pi-magic-context", "version": version}),
        encoding="utf-8",
    )
    (root / "dist").mkdir(exist_ok=True)
    (root / "dist" / "index.js").write_text("// stub\n", encoding="utf-8")
    return root


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home / ".hermes"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    return home


def _wire_config():
    config = Path(cli.hermes_config_path())
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        "context:\n"
        "  engine: magic-context\n"
        "memory:\n"
        "  provider: magic_context\n"
        "plugins:\n"
        "  enabled:\n"
        "    - magic-hermes\n",
        encoding="utf-8",
    )


def _run_doctor(
    tmp_path,
    monkeypatch,
    isolated_home,
    doctor_report,
    full_integrity=False,
    json_output=False,
    sidecar_error=None,
    hello_report=None,
    doctor_error=None,
    ctor_sink=None,
    config_writer=None,
):
    """Run cli.run_doctor against a patched sidecar.

    ``doctor_report`` is the dict the mocked ``doctor`` RPC returns;
    ``sidecar_error`` (if set) makes every sidecar call raise instead;
    ``hello_report`` merges additive fields into the hello response
    (e.g. ``bind_state``); ``doctor_error`` makes only the ``doctor``
    call raise (hello stays healthy — the deferred-bind failure
    channel); ``ctor_sink`` (a list) collects the RuntimeClient
    constructor kwargs; ``config_writer`` replaces the default wired
    config fixture (the lease-aware wiring-row tests).
    Returns ``(rc, doctor_call_params)``; the caller reads stdout via
    its own ``capsys``.
    """
    from magic_hermes import historian_guard as hg

    db = tmp_path / "context.db"
    if not db.exists():
        hg.make_fixture_db(db)
    monkeypatch.setenv("MAGIC_CONTEXT_DB_PATH", str(db))
    if config_writer is None:
        _wire_config()
    else:
        config_writer()

    tested = cli.tested_magic_context_version()
    package = make_package(tmp_path / "pkg", tested)
    series = ".".join(map(str, cli.supported_magic_context_series()))

    sidecar = mock.MagicMock()

    def _call(method, params=None, timeout=60):
        if sidecar_error is not None:
            raise sidecar_error
        if method == "hello":
            hello = {"harness": "hermes", "package_version": tested}
            if hello_report:
                hello.update(hello_report)
            return hello
        if doctor_error is not None:
            raise doctor_error
        report = {
            "database_health": "ok",
            "core_symbols_ready": True,
            "supported_series": series,
        }
        report.update(doctor_report)
        return report

    sidecar.call.side_effect = _call
    client = mock.MagicMock()
    client.__enter__.return_value = sidecar
    client.__exit__.return_value = False

    def _capture_ctor(*args, **kwargs):
        if ctor_sink is not None:
            ctor_sink.append(kwargs)
        return client

    with (
        mock.patch.object(
            cli, "discover_installations", return_value=[(package, tested)]
        ),
        mock.patch.object(cli, "RuntimeClient", side_effect=_capture_ctor),
        # the retry backoff is real wall-clock sleep; these tests exercise
        # the report mapping, not the timing, so zero it out
        mock.patch.object(cli, "_SIDECAR_RETRY_BACKOFF_S", 0.0),
    ):
        rc = cli.run_doctor(json_output=json_output, full_integrity=full_integrity)
    doctor_calls = [c for c in sidecar.call.call_args_list if c.args[0] == "doctor"]
    params = doctor_calls[0].args[1] if doctor_calls else None
    return rc, params


def _degraded_report():
    # the exact emission shape of runtime.mjs runtimeDoctor when the size
    # gate trips on the live 3.4 GB store
    return {
        "database_health": "skipped:store-size 3690000000 > 1610612736",
        "scan_mode": "metadata",
        "store_bytes": 3690000000,
        "probe_ms": 4.3,
    }


class TestDegradedScanContract:
    def test_store_gate_skip_is_warn_and_keeps_verdict(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        rc, _ = _run_doctor(tmp_path, monkeypatch, isolated_home, _degraded_report())
        out = capsys.readouterr().out
        # maestro contract: rc==0 and "FAIL 0" in stdout
        assert rc == 0
        assert "FAIL 0" in out
        # honest degradation: exactly one WARN names the gate and numbers
        assert out.count("integrity scan skipped") == 1
        assert "store-size" in out
        assert "3690000000" in out
        assert "1610612736" in out
        # actionable: the offline audit command is named
        assert "PRAGMA quick_check" in out
        assert "sqlite3" in out
        # the quick_check PASS wording is reserved for real scans
        assert "quick_check ok" not in out

    def test_probe_gate_skip_keeps_the_same_contract(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        report = _degraded_report()
        report["database_health"] = "skipped:probe-ms 4300.5 > 2000"
        report["probe_ms"] = 4300.5
        rc, _ = _run_doctor(tmp_path, monkeypatch, isolated_home, report)
        out = capsys.readouterr().out
        assert rc == 0
        assert "FAIL 0" in out
        assert out.count("integrity scan skipped") == 1
        assert "probe-ms" in out
        assert "4300.5" in out

    def test_probe_error_skip_keeps_the_same_contract(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        # a store whose catalog read itself throws (locked or damaged
        # under contention) degrades exactly like a gate skip: WARN, not
        # FAIL, with the probe error quoted — the bridge omits probe_ms
        # on this path because the probe never completed
        report = _degraded_report()
        report.pop("probe_ms")
        report["database_health"] = (
            "skipped:probe-error SqliteError: database is locked"
        )
        rc, _ = _run_doctor(tmp_path, monkeypatch, isolated_home, report)
        out = capsys.readouterr().out
        assert rc == 0
        assert "FAIL 0" in out
        assert out.count("integrity scan skipped") == 1
        assert "probe-error" in out
        assert "database is locked" in out

    def test_real_scan_pass_wording_unchanged(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        rc, _ = _run_doctor(
            tmp_path,
            monkeypatch,
            isolated_home,
            {"scan_mode": "quick_check"},
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "Sidecar opened the shared DB (quick_check ok)" in out


class TestJsonContract:
    def test_json_carries_scan_fields_and_consistent_counts(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        rc, _ = _run_doctor(
            tmp_path, monkeypatch, isolated_home, _degraded_report(), json_output=True
        )
        payload = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert payload["scan_mode"] == "metadata"
        assert payload["store_bytes"] == 3690000000
        assert payload["probe_ms"] == 4.3
        # summary counts must equal the actual check counts
        counts = {"PASS": 0, "WARN": 0, "FAIL": 0, "INFO": 0}
        for check in payload["checks"]:
            counts[check["status"]] += 1
        assert payload["summary"] == {
            "pass": counts["PASS"],
            "warn": counts["WARN"],
            "fail": counts["FAIL"],
        }
        assert payload["summary"]["fail"] == 0

        # the text summary reports the same counts as the JSON summary
        _run_doctor(tmp_path, monkeypatch, isolated_home, _degraded_report())
        text = capsys.readouterr().out
        summary_line = next(
            line for line in text.splitlines() if "Summary: PASS" in line
        )
        assert f"PASS {payload['summary']['pass']}" in summary_line
        assert f"WARN {payload['summary']['warn']}" in summary_line
        assert f"FAIL {payload['summary']['fail']}" in summary_line

    def test_json_without_scan_fields_omits_them(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        # an older sidecar (no rider) reports neither scan_mode nor health
        # prefixes it does not know — the JSON shape must not invent keys.
        # The deferred-bind fields (U2) are equally additive: an old
        # sidecar reports no bind_state and the payload must not mint one.
        rc, _ = _run_doctor(tmp_path, monkeypatch, isolated_home, {}, json_output=True)
        payload = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert "scan_mode" not in payload
        assert "store_bytes" not in payload
        assert "probe_ms" not in payload
        assert "bind_state" not in payload
        assert "bind_waited_ms" not in payload


class TestHonestyInvariant:
    """No FAIL-status message may contain the literal "FAIL 0".

    maestro's verdict is `rc == 0 and "FAIL 0" in stdout`; a FAIL message
    embedding that substring would let a failing doctor masquerade as a
    pass. Checked across the hostile report shapes the doctor can emit.
    """

    @pytest.mark.parametrize(
        "report,error",
        [
            (
                {"database_health": "error:database is locked"},
                None,
            ),
            (
                {},
                RuntimeError(
                    "Runtime exited during doctor with status 1; "
                    "stderr: Error: database is locked"
                ),
            ),
            (
                {"database_health": "skipped:store-size 3690000000 > 1610612736"},
                None,
            ),
            # U3 (finding c7d63424): the typed lane-skew FAIL row must
            # obey the honesty invariant like every other FAIL row
            (
                {},
                RuntimeError(
                    "Runtime exited during hello (status 1); "
                    "stderr: [magic-context] storage fatal: refusing to "
                    "open context.db; upstream migration lane v95 is newer "
                    "than this binary supports (max v94). A pinned or stale "
                    "plugin is likely sharing this database"
                ),
            ),
        ],
    )
    def test_no_fail_message_contains_fail_zero(
        self, tmp_path, monkeypatch, isolated_home, capsys, report, error
    ):
        _run_doctor(
            tmp_path,
            monkeypatch,
            isolated_home,
            report,
            json_output=True,
            sidecar_error=error,
        )
        payload = json.loads(capsys.readouterr().out)
        fails = [c for c in payload["checks"] if c["status"] == "FAIL"]
        assert all("FAIL 0" not in c["message"] for c in fails)


class TestLaneSkewTypedVerdict:
    """U3 (finding c7d63424) — the storage-fence refusal renders ONE
    typed FAIL row in the machine-readable report: the fence's own lane
    numbers, the sanctioned adoption path, and the underlying refusal
    quoted for evidence. maestro's verdict sees FAIL 1 / rc 1 (the
    escalation lane), with count semantics identical to the generic
    sidecar-failure row it replaces (D5)."""

    FENCE = (
        "Runtime exited during hello (status 1); "
        "stderr: [magic-context] storage fatal: refusing to open "
        "context.db; upstream migration lane v95 is newer than this "
        "binary supports (max v94). A pinned or stale plugin is likely "
        "sharing this database with a newer instance; update or unpin "
        "Magic Context with 'npx @cortexkit/magic-context@latest "
        "doctor --force', then restart."
    )

    def test_json_carries_the_typed_row_with_fence_numbers(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        rc, _ = _run_doctor(
            tmp_path,
            monkeypatch,
            isolated_home,
            {},
            json_output=True,
            sidecar_error=RuntimeError(self.FENCE),
        )
        payload = json.loads(capsys.readouterr().out)
        assert rc == 1
        fails = [c for c in payload["checks"] if c["status"] == "FAIL"]
        assert len(fails) == 1
        message = fails[0]["message"]
        assert "shared-store lane skew" in message
        assert "lane v95" in message
        assert "max v94" in message
        # D3: the sanctioned adoption path is the guidance
        assert "scripts/next_magic_context_release.py" in message
        assert "scripts/sync_magic_context_release.py" in message
        assert "magic-hermes install" in message
        # the underlying refusal stays quoted — it is the evidence
        assert "storage fatal" in message
        assert payload["summary"]["fail"] == 1

    def test_text_summary_renders_the_typed_row_once(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        # D5 holds in text mode too: exactly one typed FAIL row, the
        # summary stays FAIL 1, and no row embeds the verdict substring
        rc, _ = _run_doctor(
            tmp_path,
            monkeypatch,
            isolated_home,
            {},
            sidecar_error=RuntimeError(self.FENCE),
        )
        out = capsys.readouterr().out
        assert rc == 1
        assert out.count("shared-store lane skew") == 1
        summary_line = next(line for line in out.splitlines() if "Summary:" in line)
        assert "FAIL 1" in summary_line
        assert "FAIL 0" not in out


class TestFullIntegrityPlumbing:
    def test_flag_reaches_sidecar_as_param(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        _, params = _run_doctor(
            tmp_path, monkeypatch, isolated_home, {}, full_integrity=True
        )
        capsys.readouterr()
        assert params["full_integrity"] is True

    def test_default_is_not_full_integrity(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        _, params = _run_doctor(tmp_path, monkeypatch, isolated_home, {})
        capsys.readouterr()
        assert params["full_integrity"] is False

    def test_parser_accepts_flag_and_main_plumbs_it(self):
        args = cli.build_parser().parse_args(["doctor", "--full-integrity"])
        assert args.full_integrity is True
        args = cli.build_parser().parse_args(["doctor"])
        assert args.full_integrity is False
        with mock.patch.object(cli, "run_doctor", return_value=0) as run:
            cli.main(["doctor", "--full-integrity"])
        assert run.call_args.kwargs.get("full_integrity") is True


class TestRetryBudget:
    """R2 (finding c7d63424) — the doctor sidecar pair retries exactly
    once, and only on a fast failure. The constants are the whole budget:
    fast-fail window + backoff + one fast second boot lock must fit
    inside maestro's 90 s single-shot verdict with room for the direct
    store checks, so their sum is pinned at 15 + 3 = 18 s <= 20 s."""

    def test_constants_are_positive_floats_within_budget(self):
        fast = cli._SIDECAR_FAST_FAIL_S
        backoff = cli._SIDECAR_RETRY_BACKOFF_S
        assert isinstance(fast, float) and fast > 0
        assert isinstance(backoff, float) and backoff > 0
        assert fast + backoff <= 20.0

    def test_wall_budget_fits_observer_shot(self):
        # U15/U17 (plan 0d118f58): every attempt timeout derives from the
        # remaining wall budget, so the budget itself — plus the render
        # reserve kept back for printing — is the process total that must
        # fit inside maestro's 90 s single-shot kill with room to spare.
        budget = cli._DOCTOR_WALL_BUDGET_S
        reserve = cli._DOCTOR_WALL_RENDER_RESERVE_S
        assert isinstance(budget, float) and budget > 0
        assert isinstance(reserve, float) and 0.0 < reserve < 1.0
        assert budget + reserve < 90.0
        assert budget >= cli._SIDECAR_FAST_FAIL_S + cli._SIDECAR_RETRY_BACKOFF_S


class TestDeferredBindContract:
    """U2 (plan 2026-10-31, Mode 1) — the doctor sidecar is spawned in
    deferred-bind mode, the bounded wait is passed in the doctor call,
    and bind contention renders as the honest WARN lane.

    The bridge side of the contract (U1) answers hello before the
    shared-store bind resolves; these tests pin the Python side against
    the pinned response shapes — the Node sidecar is never spawned."""

    def test_bind_contention_renders_honest_warn_verdict(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        report = {
            "database_health": (
                "skipped:bind-contention bind pending after 68000ms "
                "(budget 68000ms)"
            ),
            "scan_mode": "bind-pending",
            "bind_state": "pending",
            "bind_waited_ms": 68000,
        }
        rc, _ = _run_doctor(tmp_path, monkeypatch, isolated_home, report)
        out = capsys.readouterr().out
        # maestro contract: rc==0 and "FAIL 0" in stdout
        assert rc == 0
        assert "FAIL 0" in out
        # exactly one WARN row names the contention with its numbers
        assert out.count("bind-contention") == 1
        assert "68000ms" in out
        assert "PRAGMA quick_check" in out
        # honesty (U16c discipline): the row must NOT claim the store
        # opened or that probe reads succeeded — the bind never landed
        warn_line = next(
            line for line in out.splitlines() if "bind-contention" in line
        )
        assert "the store opened" not in warn_line
        assert "probe reads succeeded" not in warn_line
        assert "bind never landed" in warn_line
        # the quick_check PASS wording is reserved for real scans
        assert "quick_check ok" not in out

    def test_doctor_call_carries_bounded_bind_wait_and_defer_env(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        ctor_kwargs: list[dict] = []
        _, params = _run_doctor(
            tmp_path, monkeypatch, isolated_home, {}, ctor_sink=ctor_kwargs
        )
        capsys.readouterr()
        # the sidecar is spawned in deferred-bind mode
        assert ctor_kwargs, "the doctor must construct a RuntimeClient"
        assert all(
            kw.get("extra_env") == {"MAGIC_HERMES_DEFER_BIND": "1"}
            for kw in ctor_kwargs
        )
        # the bounded wait rides the doctor call params: positive, and
        # derived from the wall budget minus the margin (75 - 0.25 - 2)
        assert params is not None
        bind_wait_s = params["bind_wait_s"]
        assert isinstance(bind_wait_s, float)
        assert 0.0 < bind_wait_s <= 75.0 - 0.25
        assert bind_wait_s <= 75.0 - 0.25 - 2.0 + 5.0  # elapsed allowance

    def test_raised_wall_budget_keeps_bind_wait_under_rpc_timeout(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        # d-m1cli (P1): the degraded-scan WARN row's own remedy raises
        # MAGIC_CONTEXT_DOCTOR_WALL_BUDGET_S past ~302 s and re-runs
        # --full-integrity. The bind wait must derive from the SAME
        # min(300, budget) cap as the doctor RPC timeout, so the
        # sidecar's degraded response always precedes the Python
        # timeout — never inverting the honest WARN into a "Runtime
        # timed out after 300.0s" FAIL on the remedy path.
        monkeypatch.setenv(cli._DOCTOR_WALL_BUDGET_ENV, "400")
        _, params = _run_doctor(tmp_path, monkeypatch, isolated_home, {})
        capsys.readouterr()
        assert params is not None
        bind_wait_s = params["bind_wait_s"]
        assert isinstance(bind_wait_s, float)
        # min(300.0, ~399.75) - 2.0: the degraded answer lands at the
        # bind wait, strictly before the 300 s client timeout fires
        assert 0.0 < bind_wait_s <= 300.0 - cli._DOCTOR_BIND_WAIT_MARGIN_S

    def test_bound_state_renders_in_handshake_row_and_json(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        report = {"bind_state": "bound", "scan_mode": "quick_check"}
        rc, _ = _run_doctor(
            tmp_path,
            monkeypatch,
            isolated_home,
            report,
            hello_report={"bind_state": "bound"},
            json_output=True,
        )
        payload = json.loads(capsys.readouterr().out)
        assert rc == 0
        # additive fields ride the JSON payload when present
        assert payload["bind_state"] == "bound"
        assert payload["scan_mode"] == "quick_check"
        # the handshake PASS row names the bind state
        handshake = next(
            c for c in payload["checks"] if "handshake ok" in c["message"]
        )
        assert handshake["status"] == "PASS"
        assert "bind=bound" in handshake["message"]

    def test_pending_handshake_without_bind_state_keeps_row_shape(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        # an old sidecar reports no bind_state: the handshake row keeps
        # today's wording byte-for-byte (additive-absence)
        rc, _ = _run_doctor(tmp_path, monkeypatch, isolated_home, {})
        out = capsys.readouterr().out
        assert rc == 0
        handshake = next(
            line for line in out.splitlines() if "handshake ok" in line
        )
        assert "bind=" not in handshake

    def test_json_carries_bind_waited_ms_additively(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        report = {
            "database_health": (
                "skipped:bind-contention bind pending after 73000ms "
                "(budget 73000ms)"
            ),
            "scan_mode": "bind-pending",
            "bind_state": "pending",
            "bind_waited_ms": 73000,
            "bind_budget_ms": 73000,
        }
        rc, _ = _run_doctor(
            tmp_path, monkeypatch, isolated_home, report, json_output=True
        )
        payload = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert payload["bind_state"] == "pending"
        assert payload["bind_waited_ms"] == 73000
        assert payload["bind_budget_ms"] == 73000
        assert payload["scan_mode"] == "bind-pending"
        assert payload["summary"]["fail"] == 0

    def test_fence_after_hello_renders_typed_lane_skew_once(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        # the deferred-bind fence channel: hello answers (healthy — no
        # more waiting on the bind), then the rethrown module-load-path
        # refusal arrives as the doctor RPC's error. The fence sentence
        # must type it exactly like the hello-channel fence (R3).
        fence = RuntimeError(
            "doctor: Magic Context refused to open its shared context "
            "database. Reason (from /tmp/magic-context.log): "
            "[magic-context] storage fatal: refusing to open context.db; "
            "upstream migration lane v95 is newer than this binary "
            "supports (max v94). A pinned or stale plugin is likely "
            "sharing this database with a newer instance"
        )
        rc, _ = _run_doctor(
            tmp_path, monkeypatch, isolated_home, {}, doctor_error=fence
        )
        out = capsys.readouterr().out
        assert rc == 1
        assert out.count("shared-store lane skew") == 1
        assert "lane v95" in out
        assert "max v94" in out
        summary_line = next(line for line in out.splitlines() if "Summary:" in line)
        assert "FAIL 1" in summary_line

    def test_non_fence_bind_error_renders_single_generic_fail(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        # a bind failure that is neither a fence sentence nor transient
        # (structural) rethrows through the same RPC error channel and
        # renders today's generic sidecar-failure family — exactly one
        # FAIL row, rc 1, wording unchanged.
        rc, _ = _run_doctor(
            tmp_path,
            monkeypatch,
            isolated_home,
            {},
            doctor_error=RuntimeError(
                "doctor: Magic Context refused to open its shared context "
                "database. Reason (from /tmp/magic-context.log): "
                "storage fatal: disk I/O error reading the store header"
            ),
        )
        out = capsys.readouterr().out
        assert rc == 1
        assert out.count("Magic Context sidecar failed") >= 1
        fail_lines = [line for line in out.splitlines() if "FAIL" in line]
        assert all("lane skew" not in line for line in fail_lines)
        summary_line = next(line for line in out.splitlines() if "Summary:" in line)
        assert "FAIL 1" in summary_line
        assert "FAIL 0" not in out


DRIFTED_CONFIG = (
    "# hermes config (host-managed)\n"
    "language: en\n"
    "context:\n"
    "  engine: compressor\n"
    "memory:\n"
    "  provider: null\n"
    "plugins:\n"
    "  enabled:\n"
    "    - magic-hermes\n"
)


def _write_drifted_config():
    config = Path(cli.hermes_config_path())
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(DRIFTED_CONFIG, encoding="utf-8")
    return config


def _write_foreign_engine_config():
    config = Path(cli.hermes_config_path())
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        "context:\n"
        "  engine: sqlite-vec\n"
        "memory:\n"
        "  provider: null\n"
        "plugins:\n"
        "  enabled:\n"
        "    - magic-hermes\n",
        encoding="utf-8",
    )
    return config


def _write_pluginless_config():
    config = Path(cli.hermes_config_path())
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        "context:\n"
        "  engine: magic-context\n"
        "memory:\n"
        "  provider: magic_context\n",
        encoding="utf-8",
    )
    return config


def _seed_lease(isolated_home):
    from magic_hermes import wiring

    wiring.write_lease(now=100.0)


class TestLeaseAwareWiringRows:
    """U6 (plan 2026-10-31, Mode 2) — the unwired-config FAIL rows name
    lease/convergence state truthfully. Every variant keeps status FAIL
    and rc 1 (W4/R3): the doctor reports wiring, never claims activation."""

    def _wiring_rows(self, out):
        return [
            line for line in out.splitlines() if "Hermes config missing wiring" in line
        ]

    def test_lease_plus_repairable_names_convergence_pending(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        _seed_lease(isolated_home)
        rc, _ = _run_doctor(
            tmp_path,
            monkeypatch,
            isolated_home,
            {},
            config_writer=_write_drifted_config,
        )
        out = capsys.readouterr().out
        assert rc == 1
        rows = self._wiring_rows(out)
        assert len(rows) == 1
        row = rows[0]
        assert "FAIL" in row
        assert "context.engine=magic-context" in row  # the missing labels stay
        assert "wiring lease active at" in row
        lease_path = str(
            isolated_home / ".local" / "share" / "magic-hermes" / "wiring-lease.json"
        )
        assert lease_path in row
        assert "convergence pending" in row
        assert "magic-hermes install" in row

    def test_lease_plus_deliberate_names_the_override(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        _seed_lease(isolated_home)
        rc, _ = _run_doctor(
            tmp_path,
            monkeypatch,
            isolated_home,
            {},
            config_writer=_write_foreign_engine_config,
        )
        out = capsys.readouterr().out
        assert rc == 1
        rows = self._wiring_rows(out)
        assert len(rows) == 1
        row = rows[0]
        assert "sqlite-vec" in row
        assert "deliberate" in row
        assert "wiring lease active at" in row
        # the opt-out is named
        assert "delete the lease" in row

    def test_lease_present_but_plugin_lost_names_enablement_gap(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        _seed_lease(isolated_home)
        rc, _ = _run_doctor(
            tmp_path,
            monkeypatch,
            isolated_home,
            {},
            config_writer=_write_pluginless_config,
        )
        out = capsys.readouterr().out
        assert rc == 1
        rows = self._wiring_rows(out)
        assert len(rows) == 1
        row = rows[0]
        assert "plugins.enabled" in row  # missing-label for the plugin itself
        assert "lost magic-hermes" in row
        assert "cannot restore its own enablement" in row
        # no self-repair hint: convergence cannot fix this shape
        assert "convergence pending" not in row

    def test_no_lease_keeps_todays_message(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        rc, _ = _run_doctor(
            tmp_path,
            monkeypatch,
            isolated_home,
            {},
            config_writer=_write_drifted_config,
        )
        out = capsys.readouterr().out
        assert rc == 1
        rows = self._wiring_rows(out)
        assert len(rows) == 1
        row = rows[0]
        assert row.endswith("— run `magic-hermes install`")
        assert "lease" not in row
        assert "convergence" not in row

    def test_wired_config_stays_pass_regardless_of_lease(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        _seed_lease(isolated_home)
        rc, _ = _run_doctor(tmp_path, monkeypatch, isolated_home, {})
        out = capsys.readouterr().out
        assert rc == 0
        assert "Hermes config wired at" in out
        assert "Hermes config missing wiring" not in out

    def test_text_scan_fallback_renders_lease_aware_variant(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        _seed_lease(isolated_home)
        with mock.patch.dict(
            "sys.modules", {"ruamel.yaml": None, "yaml": None}
        ):
            rc, _ = _run_doctor(
                tmp_path,
                monkeypatch,
                isolated_home,
                {},
                config_writer=_write_drifted_config,
            )
        out = capsys.readouterr().out
        assert rc == 1
        rows = self._wiring_rows(out)
        assert len(rows) == 1
        row = rows[0]
        # lease-aware but honest: without a YAML parser the doctor cannot
        # classify the drift, so it must not claim convergence is pending
        assert "wiring lease active at" in row
        assert "magic-hermes install" in row
        assert "convergence pending" not in row


_OBSERVER_DRIVER = r'''
import json
import os
import sys
from pathlib import Path
from unittest import mock

from magic_hermes import cli

TESTED = os.environ["DOCTOR_TESTED_VERSION"]
RESPONSE = json.loads(os.environ["DOCTOR_SIDECAR_RESPONSE"])


class _FakeSidecar:
    doctor_calls = 0

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def call(self, method, params=None, timeout=None):
        if method == "hello":
            error = os.environ.get("DOCTOR_SIDECAR_ERROR")
            if error:
                raise RuntimeError(error)
            return {"harness": "hermes", "package_version": TESTED}
        # count attempts (before any raise) so failure regimes are
        # observable too; the doctor-only error knob is the deferred-bind
        # failure channel (hello healthy, doctor raises)
        _FakeSidecar.doctor_calls += 1
        error = os.environ.get("DOCTOR_SIDECAR_DOCTOR_ERROR")
        if error:
            raise RuntimeError(error)
        return RESPONSE


with mock.patch.object(
    cli,
    "discover_installations",
    return_value=[(Path(os.environ["DOCTOR_PACKAGE"]), TESTED)],
), mock.patch.object(cli, "RuntimeClient", _FakeSidecar):
    rc = cli.run_doctor()
    # observable call accounting for the matrix rows: proves a degraded
    # response terminates the sidecar interaction (no second long wait)
    # and pins the fast-fail retry count on failure regimes
    print(f"DOCTOR_CALLS={_FakeSidecar.doctor_calls}", file=sys.stderr)
    sys.exit(rc)
'''


class TestObserverBudgetMatrix:
    """U17 (plan 0d118f58, finding c7d63424) — the forced-regime matrix
    under a 90 s observer.

    maestro's phase-2 verdict runs the real ``magic-hermes doctor``
    process single-shot with a 90 s kill (phase2.py:296-316: rc124 ->
    ERROR inconclusive-timeout). Each row drives the real CLI entry in a
    subprocess under that same 90 s enforcement and asserts the invariant
    the finding broke: a verdict always renders — rc 0 with "FAIL 0" for
    the healthy regime and for every degraded one, never a hang.

    The Node sidecar is faked in-driver (these suites never spawn Node);
    each regime's response mirrors the bridge contract shapes pinned by
    TestDegradedScanContract. The ``skipped:deadline`` *emission* is the
    even lane's unit (U14); this row pins the CLI-side verdict invariant
    for that shape regardless of which side mints it."""

    OBSERVER_BUDGET_S = 90.0

    def _run_row(self, tmp_path, isolated_home, env_forces, response=None):
        """Run one matrix row as a real subprocess observer.

        Returns ``(proc, elapsed)``; the subprocess timeout is the 90 s
        observer budget itself — a hang fails the row exactly the way
        maestro's phase-2 verdict would ERROR on rc124.
        """
        from magic_hermes import historian_guard as hg

        db = tmp_path / "context.db"
        hg.make_fixture_db(db)
        hg.apply_guard(db, verify=False)
        _wire_config()
        tested = cli.tested_magic_context_version()
        package = make_package(tmp_path / "pkg", tested)
        series = ".".join(map(str, cli.supported_magic_context_series()))

        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("MAGIC_CONTEXT_", "MAGIC_HERMES_"))
        }
        payload = {"database_health": "ok"}
        if response:
            payload.update(response)
        env.update(
            {
                "HOME": str(Path.home()),
                "PYTHONPATH": str(Path(cli.__file__).resolve().parents[1]),
                "MAGIC_CONTEXT_DB_PATH": str(db),
                "DOCTOR_TESTED_VERSION": tested,
                "DOCTOR_PACKAGE": str(package),
                "DOCTOR_SIDECAR_RESPONSE": json.dumps(
                    {
                        "core_symbols_ready": True,
                        "supported_series": series,
                        **payload,
                    }
                ),
            }
        )
        env.update(env_forces)
        started = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "-c", _OBSERVER_DRIVER],
            capture_output=True,
            text=True,
            timeout=self.OBSERVER_BUDGET_S,
            env=env,
            cwd=str(tmp_path),
        )
        elapsed = time.monotonic() - started
        assert elapsed < self.OBSERVER_BUDGET_S
        return proc

    def test_healthy_regime_renders_pass_verdict(self, tmp_path, isolated_home):
        proc = self._run_row(tmp_path, isolated_home, {})
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "FAIL 0" in proc.stdout
        assert "quick_check ok" in proc.stdout

    def test_store_size_gate_degrades_to_warn_not_hang(
        self, tmp_path, isolated_home
    ):
        proc = self._run_row(
            tmp_path,
            isolated_home,
            {"MAGIC_CONTEXT_DOCTOR_SCAN_MAX_BYTES": "4096"},
            {"database_health": "skipped:store-size 3690000000 > 4096"},
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "FAIL 0" in proc.stdout
        assert "store-size" in proc.stdout
        assert "WARN 1 / FAIL 0" in proc.stdout

    def test_probe_ms_gate_degrades_to_warn_not_hang(
        self, tmp_path, isolated_home
    ):
        proc = self._run_row(
            tmp_path,
            isolated_home,
            {"MAGIC_CONTEXT_DOCTOR_PROBE_MAX_MS": "0.001"},
            {"database_health": "skipped:probe-ms 4300.5 > 0.001"},
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "FAIL 0" in proc.stdout
        assert "probe-ms" in proc.stdout
        assert "WARN 1 / FAIL 0" in proc.stdout

    def test_scan_deadline_gate_degrades_to_warn_not_hang(
        self, tmp_path, isolated_home
    ):
        proc = self._run_row(
            tmp_path,
            isolated_home,
            {"MAGIC_CONTEXT_DOCTOR_SCAN_DEADLINE_S": "0.001"},
            {"database_health": "skipped:deadline 12.5 > 0.001"},
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "FAIL 0" in proc.stdout
        assert "deadline" in proc.stdout
        assert "WARN 1 / FAIL 0" in proc.stdout

    def test_exhausted_wall_budget_renders_verdict_without_sidecar(
        self, tmp_path, isolated_home
    ):
        proc = self._run_row(
            tmp_path,
            isolated_home,
            {"MAGIC_CONTEXT_DOCTOR_WALL_BUDGET_S": "0"},
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "FAIL 0" in proc.stdout
        assert "wall-budget" in proc.stdout
        assert "PRAGMA quick_check" in proc.stdout
        assert "quick_check ok" not in proc.stdout

    def test_lane_skew_fence_renders_typed_fail_within_observer_shot(
        self, tmp_path, isolated_home
    ):
        # U3 (finding c7d63424): a fence-refusing store renders the typed
        # lane-skew FAIL row inside the 90 s single-shot budget — rc 1
        # and FAIL 1, the escalation lane — with no extra spawns: the
        # typed row is minted inside the existing failure branch.
        fence = (
            "Runtime exited during hello (status 1); "
            "stderr: [magic-context] storage fatal: refusing to open "
            "context.db; upstream migration lane v95 is newer than this "
            "binary supports (max v94). A pinned or stale plugin is "
            "likely sharing this database with a newer instance"
        )
        proc = self._run_row(
            tmp_path,
            isolated_home,
            {"DOCTOR_SIDECAR_ERROR": fence},
        )
        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert "shared-store lane skew" in proc.stdout
        assert "lane v95" in proc.stdout
        assert "scripts/sync_magic_context_release.py" in proc.stdout
        assert "/ FAIL 1" in proc.stdout

    # --- bind-regime rows (plan 2026-10-31 units U1/U3, Mode 1) ----------

    def test_bind_pending_regime_renders_warn_verdict(self, tmp_path, isolated_home):
        # The deferred-bind doctor sidecar degrades the store lanes to
        # `skipped:bind-contention` when the shared-store bind does not
        # land inside the doctor's remaining budget. Under the observer
        # the verdict must still render: rc 0, "FAIL 0", the
        # bind-contention WARN present. (The honest per-lane wording for
        # the bind-contention prefix — no "store opened" claim — is unit
        # U2's contract, landed with the even implement lane; this row
        # pins the CLI-side budget invariant either way.)
        proc = self._run_row(
            tmp_path,
            isolated_home,
            {},
            {
                "database_health": (
                    "skipped:bind-contention bind pending after "
                    "68000ms (budget 68000ms)"
                ),
                "scan_mode": "bind-pending",
                "bind_state": "pending",
                "bind_waited_ms": 68000,
            },
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "FAIL 0" in proc.stdout
        assert "bind-contention" in proc.stdout
        assert "WARN 1 / FAIL 0" in proc.stdout

    def test_bind_never_lands_regime_renders_without_second_wait(
        self, tmp_path, isolated_home
    ):
        # The bind-never-lands regime: the same degraded shape with the
        # full-budget waited figure. Receiving the degraded response
        # must TERMINATE the sidecar interaction — no second long wait
        # (retry or re-spawn) after the sidecar already reported
        # budget-bound bind contention, or the 90 s observer shot would
        # be spent twice. The driver's call accounting makes that
        # observable: exactly one doctor call.
        proc = self._run_row(
            tmp_path,
            isolated_home,
            {},
            {
                "database_health": (
                    "skipped:bind-contention bind pending after "
                    "73000ms (budget 73000ms)"
                ),
                "scan_mode": "bind-pending",
                "bind_state": "pending",
                "bind_waited_ms": 73000,
            },
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "FAIL 0" in proc.stdout
        assert "bind-contention" in proc.stdout
        assert "DOCTOR_CALLS=1" in proc.stderr

    def test_fence_after_hello_renders_typed_fail_within_observer_shot(
        self, tmp_path, isolated_home
    ):
        # The deferred-bind fence channel: hello answers (the handshake
        # no longer waits for the bind), then the rethrown module-load
        # path refusal arrives as the doctor RPC's error. It must render
        # the SAME typed lane-skew FAIL row the hello-channel fence
        # does — the fence sentence survives into the RPC error message
        # — inside the observer shot, with exactly the one fast-fail
        # retry (two doctor calls).
        fence = (
            "doctor: Magic Context refused to open its shared context "
            "database. Reason (from /tmp/magic-context.log): "
            "[magic-context] storage fatal: refusing to open context.db; "
            "upstream migration lane v95 is newer than this binary "
            "supports (max v94). A pinned or stale plugin is likely "
            "sharing this database with a newer instance"
        )
        proc = self._run_row(
            tmp_path,
            isolated_home,
            {"DOCTOR_SIDECAR_DOCTOR_ERROR": fence},
        )
        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert proc.stdout.count("shared-store lane skew") == 1
        assert "lane v95" in proc.stdout
        assert "max v94" in proc.stdout
        assert "/ FAIL 1" in proc.stdout
        assert "DOCTOR_CALLS=2" in proc.stderr


class TestDeploySmoke:
    """U17 deploy smoke — the interpreter maestro probes must carry the
    newest tagged release of magic-hermes. Gated behind
    MAGIC_HERMES_DEPLOY_SMOKE=1 (the ``release.py --deploy`` lane sets it);
    the ordinary test lane skips, so the rider adds no skips to it.

    With MAGIC_HERMES_DEPLOY_VENV set, the installed version is resolved by
    the TARGET venv's own interpreter — the one maestro actually probes —
    instead of this (development) interpreter, whose metadata can be stale."""

    def test_installed_version_matches_newest_tag(self):
        if os.environ.get("MAGIC_HERMES_DEPLOY_SMOKE") != "1":
            pytest.skip("deploy smoke runs only with MAGIC_HERMES_DEPLOY_SMOKE=1")
        from importlib import metadata

        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        tags = subprocess.run(
            ["git", "-C", root, "tag", "-l", "v*"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        assert tags, "no v* tags found in the release repository"
        newest = max(tags, key=lambda t: tuple(map(int, t[1:].split("."))))
        target = os.environ.get("MAGIC_HERMES_DEPLOY_VENV")
        if target:
            probe = subprocess.run(
                [
                    str(Path(target) / "bin" / "python"),
                    "-c",
                    "import importlib.metadata as m; "
                    "print(m.version('magic-hermes'))",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            assert probe.returncode == 0, (
                f"deploy target venv {target} could not resolve magic-hermes "
                f"metadata: {(probe.stderr or probe.stdout).strip()}"
            )
            installed = probe.stdout.strip()
        else:
            installed = metadata.version("magic-hermes")
        assert installed == newest[1:], (
            f"deployed interpreter has magic-hermes {installed} but the "
            f"newest tag is {newest}"
        )


def _boot_transient_store(
    tmp_path, *, historian_age_h, historian_status="success", source_fresh_h=None
):
    """Build a tmp shared store for boot-transient lane tests.

    Mirrors the production shape the corroboration gate probes: a
    readable schema lane, a historian_runs row at the requested age,
    optionally a fresher ``source_contents`` write (the live observed
    shape where the historian idles while sessions keep writing), and
    the classification guard applied.
    """
    import sqlite3

    from magic_hermes import historian_guard as hg

    db = tmp_path / "context.db"
    hg.make_fixture_db(db)
    con = sqlite3.connect(db)
    con.execute("create table schema_migrations (version integer primary key)")
    con.execute("insert into schema_migrations values (95)")
    now_ms = int(time.time() * 1000)
    hg.insert_run(
        con,
        status=historian_status,
        created_at=now_ms - int(historian_age_h * 3_600_000),
    )
    if source_fresh_h is not None:
        con.execute(
            "create table source_contents "
            "(id integer primary key, created_at integer)"
        )
        con.execute(
            "insert into source_contents values (1, ?)",
            (now_ms - int(source_fresh_h * 3_600_000),),
        )
    con.commit()
    con.close()
    hg.apply_guard(db)
    return db


class TestBootTransientClassifier:
    """Unit 1 (finding d59758598379): the boot-transient classifier.

    Exact-substring recognition of the boot-window resource-exhaustion
    family across both observed shapes, with negative controls pinning
    the scope guard (hello-only, negative statuses only).
    """

    @staticmethod
    def _wrap(text):
        return f"Magic Context sidecar failed: {text}"

    @pytest.mark.parametrize(
        "text,label",
        [
            (
                "Runtime exited during hello with status -6; request was "
                "not replayed; stderr: ... uv_thread_create ...",
                "hello-signal-death",
            ),
            (
                "Runtime timed out after 60.0s during hello; "
                "request was not replayed",
                "hello-timeout",
            ),
            ("can't start new thread", "thread-starvation"),
            (
                "Could not start Magic Context runtime: "
                "[Errno 11] Resource temporarily unavailable",
                "spawn-eagain",
            ),
        ],
    )
    def test_pinned_shapes_match(self, text, label):
        assert cli._sidecar_boot_transient([self._wrap(text)]) == label

    def test_pair_join_matches_split_sentence(self):
        # the real stderr-tail-cut shape: the first attempt's text cut at
        # a sentence boundary, the retry completing the sentence — the
        # wrapper-stripped space join re-types it (mirrors the skew
        # classifier's join; a mid-word cut is not a claimed shape)
        first = self._wrap("Runtime exited during")
        second = self._wrap(
            "hello with status -6; request was not replayed"
        )
        assert cli._sidecar_boot_transient([first, second]) == (
            "hello-signal-death"
        )

    @pytest.mark.parametrize(
        "text",
        [
            # positive exit at hello is a clean refusal, not starvation
            "Runtime exited during hello with status 1; "
            "request was not replayed",
            # fence refusal / lane skew keeps its own typed FAIL
            "Runtime exited during hello (status 1); stderr: "
            "[magic-context] storage fatal: refusing to open context.db; "
            "upstream migration lane v95 is newer than this binary "
            "supports (max v94). A pinned or stale plugin is likely "
            "sharing this database",
            # non-hello methods never match
            "Runtime exited during bind with status -6; "
            "request was not replayed",
            "Runtime timed out after 60.0s during scan; "
            "request was not replayed",
            # protocol errors stay generic
            "Runtime returned invalid JSON during hello",
            # DB-health texts belong to other lanes
            "error:database is locked",
        ],
    )
    def test_negative_controls_stay_negative(self, text):
        assert cli._sidecar_boot_transient([self._wrap(text)]) is None


class TestBootTransientVerdictMatrix:
    """Unit 3 (finding d59758598379): WARN only when corroborated.

    The verdict flip — a classified boot transient with a corroborated
    store renders one WARN (rc 0, "FAIL 0" for maestro's evaluator);
    every other combination renders today's generic FAIL verbatim.
    """

    SHAPE_1 = RuntimeError(
        "Runtime exited during hello with status -6; request was not "
        "replayed; stderr: ... uv_thread_create ..."
    )
    SHAPE_2 = RuntimeError("can't start new thread")

    def _run(self, tmp_path, monkeypatch, isolated_home, capsys, error):
        rc, _ = _run_doctor(
            tmp_path,
            monkeypatch,
            isolated_home,
            {},
            sidecar_error=error,
        )
        return rc, capsys.readouterr().out

    def test_shape1_corroborated_is_warn(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        _boot_transient_store(tmp_path, historian_age_h=0.1)
        rc, out = self._run(tmp_path, monkeypatch, isolated_home, capsys, self.SHAPE_1)
        assert rc == 0
        assert "FAIL 0" in out
        assert out.count("WARN") >= 1
        assert "boot transient (hello-signal-death)" in out
        assert "guard active" in out

    def test_shape2_pair_corroborated_is_warn(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        _boot_transient_store(tmp_path, historian_age_h=0.1)
        rc, out = self._run(tmp_path, monkeypatch, isolated_home, capsys, self.SHAPE_2)
        assert rc == 0
        assert "FAIL 0" in out
        assert "boot transient (thread-starvation)" in out
        assert "(fast-fail retry)" in out

    def test_historian_idle_source_fresh_corroborates(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        # the live observed shape: historian idle 40 h while sessions
        # keep writing source_contents minutes ago
        _boot_transient_store(
            tmp_path, historian_age_h=40.0, source_fresh_h=0.05
        )
        rc, out = self._run(tmp_path, monkeypatch, isolated_home, capsys, self.SHAPE_2)
        assert rc == 0
        assert "boot transient (thread-starvation)" in out
        assert "source_contents" in out

    def test_stale_store_keeps_fail_verbatim(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        _boot_transient_store(tmp_path, historian_age_h=48.0)
        rc, out = self._run(tmp_path, monkeypatch, isolated_home, capsys, self.SHAPE_2)
        wrapped = "Magic Context sidecar failed: can't start new thread"
        expected = f"{wrapped} (fast-fail retry) {wrapped}"
        assert rc == 1
        assert expected in out
        assert "boot transient" not in out

    def test_failed_historian_row_keeps_fail(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        import sqlite3

        from magic_hermes import historian_guard as hg

        db = _boot_transient_store(tmp_path, historian_age_h=0.1)
        con = sqlite3.connect(db)
        hg.insert_run(
            con,
            status="failed",
            failure_reason="boom",
            created_at=int(time.time() * 1000) - 3_600_000,
        )
        con.close()
        rc, out = self._run(tmp_path, monkeypatch, isolated_home, capsys, self.SHAPE_2)
        assert rc == 1
        assert "boot transient" not in out

    def test_skew_wins_over_transient(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        _boot_transient_store(tmp_path, historian_age_h=0.1)
        error = RuntimeError(
            "can't start new thread; stderr: [magic-context] storage "
            "fatal: refusing to open context.db; upstream migration lane "
            "v95 is newer than this binary supports (max v94). A pinned "
            "or stale plugin is likely sharing this database"
        )
        rc, out = self._run(tmp_path, monkeypatch, isolated_home, capsys, error)
        assert rc == 1
        assert "shared-store lane skew" in out
        assert "boot transient" not in out

    def test_healthy_run_has_no_new_rows(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        rc, out = self._run(tmp_path, monkeypatch, isolated_home, capsys, None)
        assert rc == 0
        assert "boot transient" not in out


class TestBootTransientCorroboration:
    """Unit 2 (finding d59758598379): the fail-closed liveness gate.

    Helper-level contract of ``_boot_transient_corroboration``: every
    component read-only, every probe error meaning "not corroborated"
    (a gate that cannot see must not absolve), and the evidence string
    naming each component for the WARN row's audit trail.
    """

    def test_no_store_fails_closed(self):
        ok, evidence = cli._boot_transient_corroboration(None)
        assert ok is False
        assert evidence == "no shared store"

    def test_absent_store_file_fails_closed(self, tmp_path):
        ok, evidence = cli._boot_transient_corroboration(
            tmp_path / "absent.db"
        )
        assert ok is False
        assert evidence.startswith("store unreadable")

    def test_corrupt_store_fails_closed(self, tmp_path):
        # a file that opens but is not a database: the first probe
        # raises DatabaseError inside the gate's read block
        corrupt = tmp_path / "context.db"
        corrupt.write_bytes(b"definitely not a sqlite database")
        ok, evidence = cli._boot_transient_corroboration(corrupt)
        assert ok is False
        assert evidence.startswith("store unreadable")

    def test_fresh_historian_row_corroborates(self, tmp_path):
        # the lower-lane shape: historian_runs is the only activity
        # table and it wrote minutes ago
        db = _boot_transient_store(tmp_path, historian_age_h=0.1)
        ok, evidence = cli._boot_transient_corroboration(db)
        assert ok is True
        assert "historian_runs.created_at 0.1h ago" in evidence
        assert "migration lane v95, pending 0" in evidence
        assert "guard active" in evidence

    def test_historian_idle_source_fresh_corroborates(self, tmp_path):
        # the live observed shape: historian idle 40 h while sessions
        # keep writing source_contents minutes ago
        db = _boot_transient_store(
            tmp_path, historian_age_h=40.0, source_fresh_h=0.05
        )
        ok, evidence = cli._boot_transient_corroboration(db)
        assert ok is True
        assert "source_contents.created_at" in evidence

    def test_updated_at_column_is_consulted(self, tmp_path):
        import sqlite3

        db = _boot_transient_store(tmp_path, historian_age_h=30.0)
        con = sqlite3.connect(db)
        # notes with only an updated_at timestamp, written 0.2 h ago
        con.execute(
            "create table notes (id integer primary key, updated_at integer)"
        )
        con.execute(
            "insert into notes values (1, ?)",
            (int(time.time() * 1000) - int(0.2 * 3_600_000),),
        )
        con.commit()
        con.close()
        ok, evidence = cli._boot_transient_corroboration(db)
        assert ok is True
        assert "notes.updated_at 0.2h ago" in evidence

    def test_all_activity_stale_fails_closed(self, tmp_path):
        db = _boot_transient_store(tmp_path, historian_age_h=48.0)
        ok, evidence = cli._boot_transient_corroboration(db)
        assert ok is False
        assert evidence.startswith("stale liveness")

    def test_fresh_failed_historian_row_fails_closed(self, tmp_path):
        import sqlite3

        from magic_hermes import historian_guard as hg

        db = _boot_transient_store(tmp_path, historian_age_h=0.1)
        con = sqlite3.connect(db)
        hg.insert_run(
            con,
            status="failed",
            failure_reason="boom",
            created_at=int(time.time() * 1000) - 3_600_000,
        )
        con.close()
        ok, evidence = cli._boot_transient_corroboration(db)
        assert ok is False
        assert "failed historian row(s) in window" in evidence

    def test_guard_absent_fails_closed(self, tmp_path):
        import sqlite3

        db = tmp_path / "context.db"
        from magic_hermes import historian_guard as hg

        hg.make_fixture_db(db)
        con = sqlite3.connect(db)
        con.execute(
            "create table schema_migrations (version integer primary key)"
        )
        con.execute("insert into schema_migrations values (95)")
        hg.insert_run(
            con,
            status="success",
            created_at=int(time.time() * 1000),
        )
        con.commit()
        con.close()
        ok, evidence = cli._boot_transient_corroboration(db)
        assert ok is False
        assert evidence == "guard absent or drifted"

    def test_guard_drift_fails_closed(self, tmp_path):
        import sqlite3

        from magic_hermes import historian_guard as hg

        db = _boot_transient_store(tmp_path, historian_age_h=0.1)
        con = sqlite3.connect(db)
        con.execute(f"drop trigger {hg.TRIGGER_NAME}")
        con.execute(
            f"create trigger {hg.TRIGGER_NAME} after update on "
            "historian_runs begin select 1; end"
        )
        con.commit()
        con.close()
        ok, evidence = cli._boot_transient_corroboration(db)
        assert ok is False
        assert evidence == "guard absent or drifted"

    def test_migration_pending_is_evidence_not_a_gate(self, tmp_path):
        # the banked spec makes component 2 *queryability*: an absent
        # table counts as pending 0, and rows present are named in the
        # evidence without flipping the gate (the skew lane owns
        # migration-mismatch failures)
        import sqlite3

        db = _boot_transient_store(tmp_path, historian_age_h=0.1)
        con = sqlite3.connect(db)
        con.execute(
            "create table migration_pending "
            "(ordinal integer primary key, source text)"
        )
        con.execute("insert into migration_pending values (1, 'a')")
        con.commit()
        con.close()
        ok, evidence = cli._boot_transient_corroboration(db)
        assert ok is True
        assert "pending 1" in evidence

    def test_evidence_names_failed_row_window(self, tmp_path):
        db = _boot_transient_store(tmp_path, historian_age_h=0.1)
        _, evidence = cli._boot_transient_corroboration(db)
        assert "no failed historian rows in 72h" in evidence


class TestWriterContentionLane:
    """Unit 3 (finding d59758598379, writer lane): the WARN family.

    The doctor counts the trailing-24h FAILED historian rows from the
    SQLite writer-acquisition contention family: WARN when events exist
    or the counter cannot read the store, INFO at zero — WARN-only by
    design, so the maestro rc/FAIL health gate is untouched.
    """

    @staticmethod
    def _contention_store(tmp_path, *, rows):
        """Fixture store carrying ``(failure_reason, age_h, status)`` rows."""
        import sqlite3

        from magic_hermes import historian_guard as hg

        db = tmp_path / "context.db"
        hg.make_fixture_db(db)
        con = sqlite3.connect(db)
        now_ms = int(time.time() * 1000)
        for reason, age_h, status in rows:
            hg.insert_run(
                con,
                status=status,
                failure_reason=reason,
                created_at=now_ms - int(age_h * 3_600_000),
            )
        con.close()
        return db

    _BUSY_ROW = (
        'exception: SqliteAcquisitionBusyError message="SQLite writer '
        'acquisition remained busy" code=SQLITE_BUSY cause=Error'
    )
    _LOCKED_ROW = (
        'exception: Error message="database is locked" code=ERR_SQLITE_BUSY'
    )

    def test_counter_counts_window_and_family_only(self, tmp_path):
        db = self._contention_store(
            tmp_path,
            rows=[
                (self._BUSY_ROW, 1.0, "failed"),
                (self._LOCKED_ROW, 2.0, "failed"),
                # guard-marker noop rows are not failures
                (
                    "unclassified historian early-return "
                    "(magic-hermes classification guard v1)",
                    1.0,
                    "noop",
                ),
                # other reasoned failure families stay invisible here
                (
                    "historian output rejected: Historian returned invalid "
                    "compartments",
                    1.0,
                    "failed",
                ),
                ("exception: EmptyStreamError: stream ended", 1.0, "failed"),
                # out of the 24 h window
                (self._BUSY_ROW, 30.0, "failed"),
                # success rows never count
                (None, 1.0, "success"),
            ],
        )
        assert cli.writer_contention_failure_rows_24h(db) == 2

    def test_counter_zero_on_clean_store(self, tmp_path):
        from magic_hermes import historian_guard as hg

        db = tmp_path / "context.db"
        hg.make_fixture_db(db)
        assert cli.writer_contention_failure_rows_24h(db) == 0

    def test_counter_failopen_when_unreadable(self, tmp_path):
        bogus = tmp_path / "context.db"
        bogus.write_bytes(b"not a sqlite database at all")
        assert cli.writer_contention_failure_rows_24h(bogus) is None

    def test_counter_absent_store_is_none(self, tmp_path):
        assert (
            cli.writer_contention_failure_rows_24h(tmp_path / "missing.db")
            is None
        )

    def test_doctor_warns_with_count_when_events_exist(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        self._contention_store(
            tmp_path,
            rows=[
                (self._BUSY_ROW, 0.5, "failed"),
                (self._LOCKED_ROW, 1.0, "failed"),
            ],
        )
        rc, _ = _run_doctor(tmp_path, monkeypatch, isolated_home, {})
        out = capsys.readouterr().out
        assert rc == 0
        assert "Historian writer-contention failures (last 24h): 2 row(s)" in out
        summary = next(
            line for line in out.splitlines() if "Summary:" in line
        )
        # guard-absent + advisory provenance-drift WARN + contention WARN;
        # the FAIL gate stays closed
        assert "FAIL 0" in summary
        assert "WARN 3" in summary

    def test_doctor_info_at_zero_keeps_baseline_tally(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        from magic_hermes import historian_guard as hg

        hg.make_fixture_db(tmp_path / "context.db")
        rc, _ = _run_doctor(tmp_path, monkeypatch, isolated_home, {})
        out = capsys.readouterr().out
        assert rc == 0
        assert "Historian writer-contention failures (last 24h): 0" in out
        # baseline (guard-absent + advisory provenance-drift WARN) unchanged:
        # the family renders INFO at zero and must not shift the tally
        assert "WARN 2 / FAIL 0" in out

    def test_doctor_warns_when_counter_unreadable(
        self, tmp_path, monkeypatch, isolated_home, capsys
    ):
        from magic_hermes import historian_guard as hg

        hg.make_fixture_db(tmp_path / "context.db")
        monkeypatch.setattr(
            cli, "writer_contention_failure_rows_24h", lambda db: None
        )
        rc, _ = _run_doctor(tmp_path, monkeypatch, isolated_home, {})
        out = capsys.readouterr().out
        assert rc == 0
        assert "Historian writer-contention counter unreadable" in out
        monkeypatch.undo()
