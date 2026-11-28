from __future__ import annotations

import copy
import json
import logging
import time
from pathlib import Path

import pytest

from magic_hermes import _host_budget
from magic_hermes import engine as engine_module
from magic_hermes.engine import MagicContextEngine


class FakeClient:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []
        self.closed = False

    def __deepcopy__(self, memo):
        copied = type(self)(self.responses)
        copied.calls = self.calls
        memo[id(self)] = copied
        return copied

    def call(self, method, params=None, *, timeout=None):
        self.calls.append((method, params or {}, timeout))
        value = self.responses.get(method)
        if callable(value):
            return value(params or {})
        return value or {}

    def close(self):
        self.closed = True


def bind_result():
    return {
        "config": {
            "enabled": True,
            "execute_threshold_percentage": 65,
            "history_budget_percentage": 0.15,
        },
        "tool_schemas": [
            {"name": "ctx_search", "description": "search", "parameters": {}},
            {"name": "ctx_memory", "description": "memory", "parameters": {}},
        ],
    }


def calls_for(client, method):
    return [params for name, params, _timeout in client.calls if name == method]


def test_engine_deepcopy_creates_disconnected_client():
    def complete(**kwargs):
        return "output"

    engine = MagicContextEngine(
        client=FakeClient({"bind": bind_result()}),
        complete=complete,
        project_root="/tmp",
    )

    cloned = copy.deepcopy(engine)

    assert cloned is not engine
    assert cloned._client is not engine._client
    assert cloned._complete is complete
    assert cloned._project_root == engine._project_root


def test_engine_close_releases_private_runtime_and_session_route():
    routed = []
    client = FakeClient()
    engine = MagicContextEngine(
        client=client,
        project_root="/tmp",
        session_id="session-cleanup",
        session_route=lambda session_id, project_root: routed.append(
            (session_id, project_root)
        ),
    )

    engine.close()

    assert client.closed is True
    assert routed == [("session-cleanup", None)]
    assert engine._bound_identity is None


def test_engine_deepcopy_cleanup_is_independent_per_session():
    engine = MagicContextEngine(client=FakeClient(), project_root="/tmp")
    cloned = copy.deepcopy(engine)

    cloned.close()

    assert cloned._client.closed is True
    assert engine._client.closed is False


def test_engine_deepcopy_resolves_live_host_root_before_schema_bind(
    monkeypatch, tmp_path
):
    discovery_root = tmp_path / "discovery"
    live_root = tmp_path / "live-project"
    discovery_root.mkdir()
    live_root.mkdir()

    # The engine resolves Hermes' logical cwd via agent.runtime_cwd when it is
    # importable (e.g. the gateway venv), which ignores monkeypatch.chdir.
    # Patch the resolver to track the process cwd so both discovery-time and
    # deepcopy-time resolution stay observable.
    monkeypatch.setattr(
        "magic_hermes.engine._resolve_host_project_root",
        lambda: str(Path.cwd().resolve()),
    )
    monkeypatch.chdir(discovery_root)
    engine = MagicContextEngine(client=FakeClient({"bind": bind_result()}))
    assert engine._project_root == str(discovery_root.resolve())

    monkeypatch.chdir(live_root)
    cloned = copy.deepcopy(engine)
    schemas = cloned.get_tool_schemas()

    assert [schema["name"] for schema in schemas] == ["ctx_search", "ctx_memory"]
    method, params, _ = cloned._client.calls[0]
    assert method == "bind"
    assert params["project_root"] == str(live_root.resolve())


def test_engine_binds_real_session_and_excludes_memory_tool(tmp_path):
    client = FakeClient({"bind": bind_result()})
    engine = MagicContextEngine(client=client, project_root=tmp_path)

    engine.on_session_start("session-42", cwd=str(tmp_path))
    schemas = engine.get_tool_schemas()

    assert [schema["name"] for schema in schemas] == ["ctx_search", "ctx_memory"]
    method, params, _ = client.calls[0]
    assert method == "bind"
    assert params["session_id"] == "session-42"
    assert params["project_root"] == str(tmp_path.resolve())


def test_engine_host_gate_uses_upstream_emergency_pressure(tmp_path):
    def pressure(params):
        limit = int(params.get("context_length") or 0)
        tokens = int(params.get("input_tokens") or 0)
        return {
            "should_block": bool(limit and tokens / limit >= 0.95),
            "emergency_percentage": 95,
        }

    client = FakeClient({"bind": bind_result(), "pressure_state": pressure})
    engine = MagicContextEngine(client=client, project_root=tmp_path)
    engine.context_length = 100_000
    engine.on_session_start("threshold", cwd=str(tmp_path))

    # The shared MC execute threshold (65 in bind_result) is no longer copied
    # into Hermes. Hermes only blocks at MC's upstream emergency band.
    assert engine.threshold_tokens == 95_000
    assert engine.should_compress(64_999) is False
    assert engine.should_compress(94_999) is False
    assert engine.should_compress(95_000) is True

    engine.update_model("replacement", 200_000)
    assert engine.threshold_tokens == 190_000


def test_compress_calls_historian_and_returns_validated_view(tmp_path):
    prepared = {
        "ready": True,
        "system_prompt": "# Historian",
        "prompt": "<new_messages>history</new_messages>",
        "model": "zai/glm-4.7",
        "timeout_ms": 1_000,
    }
    compacted = [
        {"role": "system", "content": "base"},
        {"role": "system", "content": "<session-history>summary</session-history>"},
        {"role": "user", "content": "tail"},
    ]
    client = FakeClient(
        {
            "bind": bind_result(),
            "historian_decide": {
                "should_fire": True,
                "reason": "trigger",
                "boundary_snapshot": {"offset": 1, "eligibleEndOrdinal": 8},
            },
            "historian_prepare": prepared,
            "historian_publish": {"ok": True, "messages": compacted},
            "render_context": {"messages": compacted},
        }
    )
    completions = []

    def complete(**kwargs):
        completions.append(kwargs)
        return "<output />"

    engine = MagicContextEngine(
        client=client,
        complete=complete,
        project_root=tmp_path,
        session_id="compress",
    )
    result = engine.compress(
        [
            {"role": "system", "content": "base"},
            *[
                {
                    "role": "user" if index % 2 == 0 else "assistant",
                    "content": str(index),
                }
                for index in range(10)
            ],
        ]
    )

    assert result == compacted
    assert engine.compression_count == 1
    assert completions[0]["task"] == "mc_historian"
    assert completions[0]["system_prompt"] == "# Historian"


def test_compress_runs_configured_two_pass_editor(tmp_path):
    prepared = {
        "ready": True,
        "system_prompt": "# Historian",
        "prompt": "<new_messages>history</new_messages>",
        "model": "zai/glm-4.7",
        "timeout_ms": 1_000,
        "two_pass": True,
    }
    compacted = [
        {"role": "system", "content": "<session-history>edited</session-history>"},
        {"role": "user", "content": "tail"},
    ]
    publish_calls = []

    def publish(params):
        publish_calls.append(params)
        if params.get("editor_pass"):
            return {"ok": True, "messages": compacted}
        return {
            "ok": False,
            "needs_editor": True,
            "editor_system_prompt": "# Historian Editor",
            "editor_prompt": "Edit the validated draft",
        }

    client = FakeClient(
        {
            "bind": bind_result(),
            "historian_decide": {
                "should_fire": True,
                "reason": "trigger",
                "boundary_snapshot": {"offset": 1, "eligibleEndOrdinal": 8},
            },
            "historian_prepare": prepared,
            "historian_publish": publish,
            "render_context": {"messages": compacted},
        }
    )
    completions = []

    def complete(**kwargs):
        completions.append(kwargs)
        return "edited" if len(completions) == 2 else "draft"

    engine = MagicContextEngine(
        client=client,
        complete=complete,
        project_root=tmp_path,
        session_id="two-pass",
    )

    result = engine.compress(
        [
            {"role": "system", "content": "base"},
            *[
                {
                    "role": "user" if index % 2 == 0 else "assistant",
                    "content": str(index),
                }
                for index in range(10)
            ],
        ]
    )

    assert result == compacted
    assert [call["system_prompt"] for call in completions] == [
        "# Historian",
        "# Historian Editor",
    ]
    assert [call["output"] for call in publish_calls] == ["draft", "edited"]
    assert publish_calls[1]["editor_pass"] is True


def test_compress_fails_open_on_host_completion_error(tmp_path):
    original = [
        {"role": "system", "content": "base"},
        *[
            {
                "role": "user" if index % 2 == 0 else "assistant",
                "content": str(index),
            }
            for index in range(10)
        ],
    ]
    client = FakeClient(
        {
            "bind": bind_result(),
            "historian_decide": {
                "should_fire": True,
                "reason": "trigger",
                "boundary_snapshot": {"offset": 1, "eligibleEndOrdinal": 8},
            },
            "historian_prepare": {
                "ready": True,
                "system_prompt": "# Historian",
                "prompt": "history",
            },
        }
    )

    def complete(**_kwargs):
        raise LookupError("provider failed")

    engine = MagicContextEngine(
        client=client,
        complete=complete,
        project_root=tmp_path,
        session_id="fail-open",
    )

    assert engine.compress(original) is original
    assert engine.compression_count == 0


def test_compress_abort_reports_failed_outcome_after_validation_give_up(tmp_path):
    prepared = {
        "ready": True,
        "system_prompt": "# Historian",
        "prompt": "<new_messages>history</new_messages>",
        "model": "zai/glm-4.7",
        "timeout_ms": 1_000,
    }

    def publish(_params):
        return {
            "ok": False,
            "error": "invalid historian output",
            "repair_prompt": "Repair the draft",
            "system_prompt": "# Historian",
        }

    client = FakeClient(
        {
            "bind": bind_result(),
            "historian_decide": {
                "should_fire": True,
                "reason": "trigger",
                "boundary_snapshot": {"offset": 1, "eligibleEndOrdinal": 8},
            },
            "historian_prepare": prepared,
            "historian_publish": publish,
        }
    )
    original = [
        {"role": "system", "content": "base"},
        *[
            {
                "role": "user" if index % 2 == 0 else "assistant",
                "content": str(index),
            }
            for index in range(10)
        ],
    ]
    engine = MagicContextEngine(
        client=client,
        complete=lambda **_kwargs: "<output />",
        project_root=tmp_path,
        session_id="validation-give-up",
    )

    assert engine.compress(original) == original
    assert engine.compression_count == 0
    # The repair retry is an intermediate state: it publishes again without
    # recording anything, and only the final give-up classifies the pass.
    publishes = calls_for(client, "historian_publish")
    assert [params["output"] for params in publishes] == [
        "<output />",
        "<output />",
    ]
    aborts = calls_for(client, "historian_abort")
    assert len(aborts) == 1
    outcome = aborts[0]["outcome"]
    assert outcome["status"] == "failed"
    assert outcome["reason"].startswith("historian output rejected: ")
    assert "invalid historian output" in outcome["reason"]


def test_compress_abort_reports_failed_outcome_on_host_completion_error(tmp_path):
    client = FakeClient(
        {
            "bind": bind_result(),
            "historian_decide": {
                "should_fire": True,
                "reason": "trigger",
                "boundary_snapshot": {"offset": 1, "eligibleEndOrdinal": 8},
            },
            "historian_prepare": {
                "ready": True,
                "system_prompt": "# Historian",
                "prompt": "history",
            },
        }
    )

    def complete(**_kwargs):
        raise TimeoutError("auxiliary completion timed out")

    engine = MagicContextEngine(
        client=client,
        complete=complete,
        project_root=tmp_path,
        session_id="aux-timeout",
    )
    original = [
        {"role": "system", "content": "base"},
        *[
            {
                "role": "user" if index % 2 == 0 else "assistant",
                "content": str(index),
            }
            for index in range(10)
        ],
    ]

    assert engine.compress(original) == original
    assert engine.compression_count == 0
    aborts = calls_for(client, "historian_abort")
    assert len(aborts) == 1
    outcome = aborts[0]["outcome"]
    assert outcome["status"] == "failed"
    assert "TimeoutError" in outcome["reason"]
    assert "auxiliary completion timed out" in outcome["reason"]


def test_compress_success_never_aborts_or_classifies(tmp_path):
    prepared = {
        "ready": True,
        "system_prompt": "# Historian",
        "prompt": "<new_messages>history</new_messages>",
        "model": "zai/glm-4.7",
        "timeout_ms": 1_000,
    }
    compacted = [
        {"role": "system", "content": "base"},
        {"role": "system", "content": "<session-history>summary</session-history>"},
        {"role": "user", "content": "tail"},
    ]
    client = FakeClient(
        {
            "bind": bind_result(),
            "historian_decide": {
                "should_fire": True,
                "reason": "trigger",
                "boundary_snapshot": {"offset": 1, "eligibleEndOrdinal": 8},
            },
            "historian_prepare": prepared,
            "historian_publish": {"ok": True, "messages": compacted},
            "render_context": {"messages": compacted},
        }
    )
    engine = MagicContextEngine(
        client=client,
        complete=lambda **_kwargs: "<output />",
        project_root=tmp_path,
        session_id="success-no-abort",
    )

    assert (
        engine.compress(
            [
                {"role": "system", "content": "base"},
                *[
                    {
                        "role": "user" if index % 2 == 0 else "assistant",
                        "content": str(index),
                    }
                    for index in range(10)
                ],
            ]
        )
        == compacted
    )
    assert calls_for(client, "historian_abort") == []


def test_select_context_keeps_upstream_tag_transform_without_compartments(tmp_path):
    original = [{"role": "user", "content": "hello"}]
    tagged = [{"role": "user", "content": "§1§ hello"}]
    client = FakeClient(
        {
            "bind": bind_result(),
            "render_context": {
                "messages": tagged,
                "history": "",
                "scheduler_decision": "defer",
            },
        }
    )
    engine = MagicContextEngine(
        client=client,
        project_root=tmp_path,
        session_id="render-tags",
    )

    assert engine.select_context(original) == tagged


def test_on_turn_complete_uses_upstream_trigger_to_schedule_background_historian(
    monkeypatch, tmp_path
):
    boundary = {"offset": 1, "eligibleEndOrdinal": 8}
    client = FakeClient(
        {
            "bind": bind_result(),
            "observe": {"raw_message_count": 10},
            "historian_decide": {
                "should_fire": True,
                "reason": "projected_headroom",
                "boundary_snapshot": boundary,
            },
        }
    )
    engine = MagicContextEngine(
        client=client,
        complete=lambda **_kwargs: "unused",
        project_root=tmp_path,
        session_id="async-trigger",
    )
    scheduled = []

    def capture(messages, snapshot):
        scheduled.append((messages, snapshot))
        return True

    monkeypatch.setattr(engine, "_schedule_historian", capture)
    monkeypatch.setattr(engine, "_schedule_dreamer", lambda: False)
    messages = [{"role": "user", "content": "turn"}]

    engine.on_turn_complete(messages)

    assert scheduled == [(messages, boundary)]
    methods = [method for method, _params, _timeout in client.calls]
    assert methods[-2:] == ["observe", "historian_decide"]


def test_tool_result_is_json_and_passes_current_messages(tmp_path):
    client = FakeClient(
        {
            "bind": bind_result(),
            "tool": {"text": "found", "is_error": False},
        }
    )
    engine = MagicContextEngine(
        client=client,
        project_root=tmp_path,
        session_id="tools",
    )
    messages = [{"role": "user", "content": "find it"}]

    result = json.loads(
        engine.handle_tool_call(
            "ctx_search",
            {"query": "it"},
            messages=messages,
        )
    )

    assert result == {"content": "found"}
    tool_call = next(call for call in client.calls if call[0] == "tool")
    assert tool_call[1]["messages"] == messages


def _usage_engine(tmp_path):
    client = FakeClient({"bind": bind_result()})
    engine = MagicContextEngine(
        client=client, project_root=tmp_path, session_id="usage-session"
    )
    engine.context_length = 1_000_000
    return engine, client


def _usage_update_tokens(client):
    return [
        params["input_tokens"]
        for method, params, _ in client.calls
        if method == "usage_update"
    ]


def test_update_from_response_counts_cached_prompt(tmp_path):
    # Hermes-normalized usage on a cached route: almost the whole prompt is cache.
    engine, client = _usage_engine(tmp_path)
    engine.update_from_response(
        {
            "input_tokens": 12,
            "cache_read_tokens": 32_396,
            "cache_write_tokens": 939_799,
            "prompt_tokens": 972_207,
            "output_tokens": 471,
            "completion_tokens": 471,
            "total_tokens": 972_678,
        }
    )
    assert engine.last_prompt_tokens == 972_207
    assert _usage_update_tokens(client)[-1] == 972_207


def test_update_from_response_sums_cache_buckets_without_prompt_tokens(tmp_path):
    engine, client = _usage_engine(tmp_path)
    engine.update_from_response(
        {"input_tokens": 12, "cache_read_tokens": 100, "cache_write_tokens": 900}
    )
    assert engine.last_prompt_tokens == 1_012
    assert _usage_update_tokens(client)[-1] == 1_012


def test_update_from_response_uncached_usage_unchanged(tmp_path):
    engine, client = _usage_engine(tmp_path)
    engine.update_from_response({"input_tokens": 5_000, "output_tokens": 10})
    assert engine.last_prompt_tokens == 5_000
    assert _usage_update_tokens(client)[-1] == 5_000


# --- Writer-acquisition contention retry family (plan 2026-11-28 U2) ---
#
# Transient SQLITE_BUSY writer-acquisition failures must not fail whole
# historian passes: the affected store round-trips retry a bounded number of
# times, and only exhaustion (or a lost lease / foreign error) records the
# same reasoned failed row as before.


class SqliteAcquisitionBusyError(RuntimeError):
    """Mirrors the vendored dist's acquisition-contention exception name."""


class EmptyStreamError(RuntimeError):
    """A non-contention failure family (stream/produce side)."""


def _contention_error(message: str = "database is locked") -> Exception:
    return SqliteAcquisitionBusyError(message)


def _decide_response() -> dict:
    return {
        "should_fire": True,
        "reason": "trigger",
        "boundary_snapshot": {"offset": 1, "eligibleEndOrdinal": 8},
    }


def _prepared() -> dict:
    return {
        "ready": True,
        "system_prompt": "# Historian",
        "prompt": "<new_messages>history</new_messages>",
        "model": "zai/glm-4.7",
        "timeout_ms": 1_000,
    }


_COMPACTED = [
    {"role": "system", "content": "base"},
    {"role": "system", "content": "<session-history>summary</session-history>"},
    {"role": "user", "content": "tail"},
]


def _messages() -> list[dict]:
    return [
        {"role": "system", "content": "base"},
        *[
            {
                "role": "user" if index % 2 == 0 else "assistant",
                "content": str(index),
            }
            for index in range(10)
        ],
    ]


class FlakyStore:
    """Store round-trip that raises for the first N calls, then responds."""

    def __init__(self, response, *, contention_calls=1, error=None, sleep=0.0):
        self.response = response
        self.contention_calls = contention_calls
        self.error_factory = error
        self.sleep = sleep
        self.calls = 0

    def __call__(self, _params):
        self.calls += 1
        if self.calls <= self.contention_calls:
            if self.sleep:
                time.sleep(self.sleep)
            if self.error_factory is not None:
                raise self.error_factory()
            raise _contention_error()
        return self.response


class StoreScript:
    """Callable that walks a fixed script; exhausted scripts replay the end."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = 0

    def __call__(self, _params):
        self.calls += 1
        step = self.steps[min(self.calls - 1, len(self.steps) - 1)]
        if isinstance(step, BaseException):
            raise step
        return step


@pytest.fixture
def fast_backoff(monkeypatch):
    """Keep contention backoff negligible except where bounds are asserted."""

    monkeypatch.setattr(engine_module, "_HISTORIAN_CONTENTION_BACKOFF_SECONDS", 0.001)
    monkeypatch.setattr(engine_module, "_HISTORIAN_CONTENTION_JITTER_SECONDS", 0.0)
    monkeypatch.setattr(
        engine_module, "_HISTORIAN_CONTENTION_BACKOFF_MAX_SECONDS", 0.001
    )


def _contention_client(tmp_path, **store_responses):
    responses = {
        "bind": bind_result(),
        "historian_decide": _decide_response(),
    }
    responses.update(store_responses)
    client = FakeClient(responses)
    engine = MagicContextEngine(
        client=client,
        complete=lambda **_kwargs: "<output />",
        project_root=tmp_path,
        session_id="contention",
    )
    return engine, client


def test_contention_classifier_allowlist_precision():
    assert engine_module._is_historian_contention_error(
        SqliteAcquisitionBusyError("database is locked")
    )
    assert engine_module._is_historian_contention_error(
        SqliteAcquisitionBusyError(
            "store writer acquisition remained busy after retries"
        )
    )
    assert engine_module._is_historian_contention_error(
        RuntimeError("step failed: SQLITE_BUSY_SNAPSHOT: wal snapshot stale")
    )
    assert engine_module._is_historian_contention_error(
        RuntimeError("query aborted: SQLITE_BUSY_OR_LOCKED")
    )
    assert not engine_module._is_historian_contention_error(
        EmptyStreamError("historian stream empty")
    )
    assert not engine_module._is_historian_contention_error(
        RuntimeError("historian output rejected: invalid marker value")
    )


def test_prepare_contention_retries_once_and_pass_proceeds(tmp_path, caplog, fast_backoff):
    prepare = FlakyStore(_prepared())
    engine, client = _contention_client(
        tmp_path,
        historian_prepare=prepare,
        historian_publish={"ok": True, "messages": _COMPACTED},
        render_context={"messages": _COMPACTED},
    )

    with caplog.at_level(logging.WARNING, logger="magic_hermes.engine"):
        assert engine.compress(_messages()) == _COMPACTED

    assert prepare.calls == 2
    assert calls_for(client, "historian_abort") == []
    assert engine.compression_count == 1
    retry_warnings = [
        record
        for record in caplog.records
        if "writer-acquisition contention" in record.getMessage()
    ]
    assert len(retry_warnings) == 1
    assert "attempt 1" in retry_warnings[0].getMessage()


def test_initial_publish_contention_retries_and_publishes(tmp_path, fast_backoff):
    publish = FlakyStore({"ok": True, "messages": _COMPACTED})
    engine, client = _contention_client(
        tmp_path,
        historian_prepare=_prepared(),
        historian_publish=publish,
        render_context={"messages": _COMPACTED},
    )

    assert engine.compress(_messages()) == _COMPACTED

    assert publish.calls == 2
    assert calls_for(client, "historian_abort") == []
    assert engine.compression_count == 1


def test_repair_publish_contention_retries(tmp_path, fast_backoff):
    repair_request = {
        "ok": False,
        "error": "invalid historian output",
        "repair_prompt": "Repair the draft",
        "system_prompt": "# Historian",
    }
    publish = StoreScript(
        repair_request,
        _contention_error(),
        {"ok": True, "messages": _COMPACTED},
    )
    engine, client = _contention_client(
        tmp_path,
        historian_prepare=_prepared(),
        historian_publish=publish,
        render_context={"messages": _COMPACTED},
    )

    assert engine.compress(_messages()) == _COMPACTED

    assert publish.calls == 3
    assert calls_for(client, "historian_abort") == []
    assert engine.compression_count == 1


def test_editor_publish_contention_retries(tmp_path, fast_backoff):
    editor_request = {
        "ok": False,
        "needs_editor": True,
        "editor_system_prompt": "# Historian editor",
        "editor_prompt": "edit the draft",
    }
    publish = StoreScript(
        editor_request,
        _contention_error(),
        {"ok": True, "messages": _COMPACTED},
    )
    engine, client = _contention_client(
        tmp_path,
        historian_prepare=_prepared(),
        historian_publish=publish,
        render_context={"messages": _COMPACTED},
    )

    assert engine.compress(_messages()) == _COMPACTED

    assert publish.calls == 3
    assert calls_for(client, "historian_abort") == []
    assert engine.compression_count == 1


def test_prepare_contention_exhaustion_fails_like_today(tmp_path, fast_backoff):
    prepare = FlakyStore(_prepared(), contention_calls=99)
    engine, client = _contention_client(tmp_path, historian_prepare=prepare)

    assert engine.compress(_messages()) == _messages()
    assert prepare.calls == 3
    assert engine.compression_count == 0
    # Prepare never opened a transaction, so there is nothing to abort; the
    # bridge records its own honest row for the prepare failure exactly as
    # it does today.
    assert calls_for(client, "historian_abort") == []


def test_publish_contention_exhaustion_records_reasoned_failure(
    tmp_path, fast_backoff
):
    publish = FlakyStore({"ok": True, "messages": _COMPACTED}, contention_calls=99)
    engine, client = _contention_client(
        tmp_path,
        historian_prepare=_prepared(),
        historian_publish=publish,
    )

    assert engine.compress(_messages()) == _messages()
    assert publish.calls == 3
    assert engine.compression_count == 0
    aborts = calls_for(client, "historian_abort")
    assert len(aborts) == 1
    outcome = aborts[0]["outcome"]
    assert outcome["status"] == "failed"
    assert outcome["reason"].startswith("SqliteAcquisitionBusyError: ")
    assert "database is locked" in outcome["reason"]


def test_prepare_non_contention_error_never_retries(tmp_path, fast_backoff):
    prepare = FlakyStore(
        _prepared(),
        contention_calls=99,
        error=lambda: EmptyStreamError("historian stream empty"),
    )
    engine, client = _contention_client(tmp_path, historian_prepare=prepare)

    assert engine.compress(_messages()) == _messages()
    assert prepare.calls == 1
    assert engine.compression_count == 0
    # Non-contention failures never retried and never opened a transaction;
    # the bridge records the row exactly as it does today.
    assert calls_for(client, "historian_abort") == []


def test_publish_contention_with_lost_lease_does_not_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module, "_HISTORIAN_LEASE_RENEW_INTERVAL_SECONDS", 0.01)
    publish = FlakyStore({"ok": True, "messages": _COMPACTED}, contention_calls=99, sleep=0.15)
    engine, client = _contention_client(
        tmp_path,
        historian_prepare=_prepared(),
        historian_publish=publish,
        historian_renew=lambda _params: {"renewed": False},
    )

    assert engine.compress(_messages()) == _messages()
    assert publish.calls == 1
    assert engine.compression_count == 0
    aborts = calls_for(client, "historian_abort")
    assert len(aborts) == 1
    outcome = aborts[0]["outcome"]
    assert outcome["status"] == "failed"
    assert "database is locked" in outcome["reason"]


def test_host_budget_exceeded_between_contention_retries_is_benign(
    tmp_path, monkeypatch, fast_backoff
):
    prepare = FlakyStore(_prepared(), contention_calls=99)
    engine, client = _contention_client(tmp_path, historian_prepare=prepare)
    original_checkpoint = _host_budget.checkpoint
    checkpoints = {"n": 0}

    def budgeted_checkpoint():
        checkpoints["n"] += 1
        if checkpoints["n"] > 2:
            # Pass start + pre-prepare are #1/#2; #3 is the wrapper's
            # pre-retry checkpoint — the host stopped waiting there.
            raise _host_budget.HostBudgetExceeded("budget spent")
        original_checkpoint()

    monkeypatch.setattr(_host_budget, "checkpoint", budgeted_checkpoint)

    assert engine.compress(_messages()) == _messages()
    assert prepare.calls == 1
    assert engine.compression_count == 0
    # The budget died before prepare opened a transaction, so there is no
    # abort outcome: the pass unwinds as a benign stop, identical to the
    # current HostBudgetExceeded semantics.
    assert calls_for(client, "historian_abort") == []


def test_contention_backoff_bounded_and_attempts_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module, "_HISTORIAN_CONTENTION_BACKOFF_SECONDS", 0.05)
    monkeypatch.setattr(engine_module, "_HISTORIAN_CONTENTION_JITTER_SECONDS", 0.01)
    monkeypatch.setattr(
        engine_module, "_HISTORIAN_CONTENTION_BACKOFF_MAX_SECONDS", 0.05
    )
    prepare = FlakyStore(_prepared(), contention_calls=99)
    engine, client = _contention_client(tmp_path, historian_prepare=prepare)

    started = time.monotonic()
    assert engine.compress(_messages()) == _messages()
    elapsed = time.monotonic() - started

    assert prepare.calls == 3  # 1 initial + 2 bounded extra attempts
    # Two sleeps at 0.05s (+<=0.01s jitter each) happened, and the total
    # added wall-clock stays far inside the configured backoff ceiling.
    assert elapsed >= 0.09
    assert elapsed <= engine_module._HISTORIAN_CONTENTION_BACKOFF_BUDGET_SECONDS + 0.5
    assert engine.compression_count == 0
