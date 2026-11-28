"""Hermes ContextEngine backed by the official Magic Context runtime."""

from __future__ import annotations

import contextlib
import contextvars
import copy
import json
import logging
import os
import random
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import _host_budget
from .runtime import RuntimeClient, RuntimeErrorBase

log = logging.getLogger(__name__)

try:
    from agent.context_engine import ContextEngine as _ContextEngineBase
except ImportError:  # pragma: no cover - Hermes is absent in isolated unit tests.
    _ContextEngineBase = object

Completion = Callable[..., str]
SessionRoute = Callable[[str, str | None], None]

# Terminal historian failures are summarized into the shared historian_runs
# table through the abort outcome; the recorded failure reason stays a
# bounded, human-readable summary rather than a full traceback.
_HISTORIAN_FAILURE_REASON_LIMIT = 300


def _historian_failure_reason(error: BaseException) -> str:
    """Concise non-empty failure summary (type + message) for telemetry."""

    summary = f"{type(error).__name__}: {error}"[:_HISTORIAN_FAILURE_REASON_LIMIT]
    return summary.strip() or type(error).__name__


# Writer-acquisition contention (the SQLITE_BUSY family) is transient: the
# upstream store's single writer slot is briefly held by a sibling historian
# pass, a doctor scan, or host tooling. The affected store round-trips retry
# a bounded number of times before the pass records an honest failed row, so
# one-off lock contention stops failing whole historian passes.
#
# Conservative allowlist over the vendored dist's contention spellings:
# ``SQLITE_BUSY`` / ``SQLITE_BUSY_SNAPSHOT`` / ``SQLITE_BUSY_OR_LOCKED``,
# SQLite's "database is locked", and the dist's acquisition-busy exception
# name. Anything outside this family is never retried.
_HISTORIAN_CONTENTION_SIGNATURES = (
    "sqliteacquisitionbusyerror",
    "sqlite_busy",
    "database is locked",
    "writer acquisition remained busy",
)
#: Extra attempts beyond the first before exhaustion records the failure.
_HISTORIAN_CONTENTION_EXTRA_ATTEMPTS = 2
#: Base backoff before a retry; doubles per attempt.
_HISTORIAN_CONTENTION_BACKOFF_SECONDS = 0.25
#: Hard cap for any single backoff sleep.
_HISTORIAN_CONTENTION_BACKOFF_MAX_SECONDS = 1.0
#: Uniform jitter added to each backoff sleep.
_HISTORIAN_CONTENTION_JITTER_SECONDS = 0.05
#: Ceiling for total added backoff wall-clock across a wrapped call.
_HISTORIAN_CONTENTION_BACKOFF_BUDGET_SECONDS = 2.0
# Upstream renews compartment leases every 60 seconds against a five-minute
# TTL; the constant is module-level so tests can exercise lease-loss races.
_HISTORIAN_LEASE_RENEW_INTERVAL_SECONDS = 60.0


def _is_historian_contention_error(error: BaseException) -> bool:
    """Whether the error is transient writer-acquisition contention.

    Matches the class name plus the message against the conservative
    SQLITE_BUSY-family allowlist; everything else returns False so foreign
    failures keep their immediate, un-retried behavior.
    """

    summary = f"{type(error).__name__}: {error}".lower()
    return any(
        signature in summary for signature in _HISTORIAN_CONTENTION_SIGNATURES
    )


def _historian_store_call(
    operation: Callable[[], Any],
    *,
    description: str,
    can_retry: Callable[[], bool] | None = None,
    before_retry: Callable[[], None] | None = None,
) -> Any:
    """Run one store round-trip, retrying bounded writer-acquisition contention.

    Contention-family errors retry up to
    ``_HISTORIAN_CONTENTION_EXTRA_ATTEMPTS`` extra times with short jittered
    backoff inside ``_HISTORIAN_CONTENTION_BACKOFF_BUDGET_SECONDS``; each
    retry warns (attempt, elapsed) for ops observability. A ``can_retry``
    gate that turns False (e.g. lost publish lease) re-raises immediately so
    the pass unwinds through the existing abort path. Any non-contention
    exception re-raises immediately, and exhausted retries re-raise the
    contention error so the unchanged recording path writes the same
    reasoned failed row as before. ``before_retry`` (the host-budget
    checkpoint) runs before each retry attempt; ``HostBudgetExceeded``
    raised there propagates unwrapped as a benign abort.
    """

    started = time.monotonic()
    backoff_remaining = _HISTORIAN_CONTENTION_BACKOFF_BUDGET_SECONDS
    for attempt in range(1, _HISTORIAN_CONTENTION_EXTRA_ATTEMPTS + 2):
        try:
            return operation()
        except Exception as error:
            if not _is_historian_contention_error(error):
                raise
            if can_retry is not None and not can_retry():
                log.warning(
                    "Magic Context historian %s hit writer-acquisition "
                    "contention without a healthy lease; not retrying",
                    description,
                )
                raise
            if attempt > _HISTORIAN_CONTENTION_EXTRA_ATTEMPTS:
                raise
            delay = min(
                _HISTORIAN_CONTENTION_BACKOFF_SECONDS * (2 ** (attempt - 1)),
                _HISTORIAN_CONTENTION_BACKOFF_MAX_SECONDS,
            )
            delay += random.uniform(0, _HISTORIAN_CONTENTION_JITTER_SECONDS)
            delay = min(delay, max(backoff_remaining, 0.0))
            log.warning(
                "Magic Context historian %s hit writer-acquisition contention "
                "(attempt %d, elapsed %.1fs); retrying in %.2fs",
                description,
                attempt,
                time.monotonic() - started,
                delay,
            )
            if delay > 0:
                time.sleep(delay)
                backoff_remaining -= delay
            if before_retry is not None:
                before_retry()
    raise AssertionError("unreachable retry loop exit")  # pragma: no cover


def _resolve_host_project_root() -> str:
    """Resolve Hermes' logical working directory, falling back to process cwd."""

    try:
        from agent.runtime_cwd import resolve_agent_cwd

        return str(resolve_agent_cwd().resolve())
    except (ImportError, OSError, RuntimeError):
        return str(Path.cwd().resolve())


class MagicContextEngine(_ContextEngineBase):
    """Use upstream Magic Context for indexing, tools, and compartment history."""

    name = "magic-context"
    emit_automatic_compaction_status = False
    protect_first_n = 0
    # Manual /compress fallback only; automatic boundaries are MC-owned.
    protect_last_n = 6
    # Hermes host gate only; normal MC maintenance runs asynchronously.
    threshold_percent = 0.95

    last_prompt_tokens = 0
    last_completion_tokens = 0
    last_total_tokens = 0
    threshold_tokens = 0
    context_length = 0
    compression_count = 0

    def __init__(
        self,
        *,
        client: RuntimeClient | None = None,
        complete: Completion | None = None,
        project_root: str | os.PathLike[str] | None = None,
        session_id: str | None = None,
        session_route: SessionRoute | None = None,
    ) -> None:
        self._client = client or RuntimeClient()
        self._complete = complete
        self._session_route = session_route
        self._project_root_pinned = project_root is not None
        self._project_root = (
            str(Path(project_root).resolve())
            if project_root is not None
            else _resolve_host_project_root()
        )
        self._session_id = session_id or "magic-hermes-bootstrap"
        self._bound_identity: tuple[str, str] | None = None
        # Sidecar generation the bind was performed against; a reap+respawn
        # (idle sweeper, crash) invalidates the bind even though the cached
        # identity matches (issue #53).
        self._bound_generation = -1
        self._tool_schemas: list[dict[str, Any]] = []
        self._config: dict[str, Any] = {}
        self._compaction_enabled = True
        self._model = ""
        self._provider = ""
        self._historian_lock = threading.Lock()
        self._historian_thread: threading.Thread | None = None
        self._maintenance_lock = threading.Lock()
        self._maintenance_thread: threading.Thread | None = None
        self._dreamer_lock = threading.Lock()
        self._dreamer_thread: threading.Thread | None = None

        self.last_prompt_tokens = 0
        self.last_completion_tokens = 0
        self.last_total_tokens = 0
        self.threshold_tokens = 0
        self.context_length = 0
        self.compression_count = 0

    def __deepcopy__(self, memo: dict[int, Any]) -> MagicContextEngine:
        """Copy configuration, never process handles, locks, or mutable state."""

        project_root = (
            self._project_root
            if self._project_root_pinned
            else _resolve_host_project_root()
        )
        copied = type(self)(
            client=copy.deepcopy(self._client, memo),
            complete=self._complete,
            project_root=project_root,
            session_id=self._session_id,
            session_route=self._session_route,
        )
        copied._project_root_pinned = self._project_root_pinned
        memo[id(self)] = copied
        copied.context_length = self.context_length
        copied.threshold_percent = self.threshold_percent
        copied.threshold_tokens = self.threshold_tokens
        copied.protect_last_n = self.protect_last_n
        copied._compaction_enabled = self._compaction_enabled
        copied._model = self._model
        copied._provider = self._provider
        return copied

    def close(self) -> None:
        """Release this session engine's private Magic Context runtime.

        Context engines are deep-copied by Hermes for individual sessions, so each
        copy owns a distinct RuntimeClient/Node sidecar. Teardown must release both
        the host routing entry and that sidecar rather than leaving it attached to
        the long-lived gateway service.
        """

        route = self._session_route
        if route is not None:
            try:
                route(self._session_id, None)
            except Exception:
                log.debug("Magic Context session-route cleanup failed", exc_info=True)
        self._client.close()
        self._bound_identity = None
        self._bound_generation = -1

    def __del__(self) -> None:
        """Best-effort cleanup when a host lifecycle omits explicit ``close()``."""

        with contextlib.suppress(Exception):
            self.close()

    def _client_generation(self) -> int:
        """Sidecar generation, tolerant of stand-in clients without one."""

        return getattr(self._client, "generation", 0)

    def _bind(self) -> bool:
        identity = (self._session_id, self._project_root)
        if (
            self._bound_identity == identity
            and self._bound_generation == self._client_generation()
        ):
            return True
        try:
            result = self._client.call(
                "bind",
                {
                    "session_id": self._session_id,
                    "project_root": self._project_root,
                },
                timeout=60,
            )
        except RuntimeErrorBase:
            log.warning("Magic Context runtime bind failed", exc_info=True)
            return False

        self._bound_identity = identity
        self._bound_generation = self._client_generation()
        self._config = dict(result.get("config") or {})
        self._compaction_enabled = bool(
            self._config.get("compaction_enabled", True)
        )
        self._tool_schemas = list(result.get("tool_schemas") or [])
        # Hermes' threshold fields represent only the synchronous safety gate.
        # Normal scheduling, including model-specific/absolute thresholds and
        # cache TTL, is owned by the upstream Magic Context runtime.
        self.threshold_percent = 0.95
        self._config_threshold_percent = self.threshold_percent
        self._base_threshold_percent = self.threshold_percent
        if self.context_length:
            self.threshold_tokens = int(self.context_length * self.threshold_percent)
        if self._model or self.context_length:
            try:
                self._client.call(
                    "model_update",
                    {
                        "session_id": self._session_id,
                        "model": self._model,
                        "provider": self._provider,
                        "context_length": self.context_length,
                    },
                    timeout=30,
                )
            except RuntimeErrorBase:
                log.debug("Magic Context model-state sync failed", exc_info=True)
        return True

    def _history_budget_tokens(self, budget_tokens: int | None = None) -> int:
        context_limit = int(budget_tokens or self.context_length or 0)
        percentage = float(self._config.get("history_budget_percentage", 0.15))
        if percentage > 1:
            percentage /= 100
        if context_limit <= 0:
            return 16_000
        return max(1_000, int(context_limit * percentage))

    def update_model(
        self,
        model: str,
        context_length: int,
        base_url: str = "",
        api_key: str = "",
        provider: str = "",
        api_mode: str = "",
    ) -> None:
        """Report host model geometry to the upstream Magic Context runtime."""

        del base_url, api_key, api_mode
        self._model = str(model or "")
        self._provider = str(provider or "")
        self.context_length = max(0, int(context_length or 0))
        self.threshold_tokens = int(self.context_length * self.threshold_percent)
        if self._bind():
            try:
                self._client.call(
                    "model_update",
                    {
                        "session_id": self._session_id,
                        "model": self._model,
                        "provider": self._provider,
                        "context_length": self.context_length,
                    },
                    timeout=30,
                )
            except RuntimeErrorBase:
                log.debug("Magic Context model-state update failed", exc_info=True)

    def update_from_response(self, usage: dict[str, Any]) -> None:
        # Pressure must count the whole prompt. Hermes normalizes usage so that
        # ``input_tokens`` is only the UNCACHED slice (Anthropic reports it that way,
        # and Hermes subtracts cache buckets out of OpenAI-style totals), while
        # ``prompt_tokens`` = input + cache_read + cache_write. With prompt caching on,
        # ``input_tokens`` stays near zero however large the session grows.
        prompt = usage.get("prompt_tokens") or (
            int(usage.get("input_tokens") or 0)
            + int(usage.get("cache_read_tokens") or 0)
            + int(usage.get("cache_write_tokens") or 0)
        )
        completion = usage.get("output_tokens") or usage.get("completion_tokens") or 0
        self.last_prompt_tokens = int(prompt)
        self.last_completion_tokens = int(completion)
        self.last_total_tokens = int(
            usage.get("total_tokens")
            or self.last_prompt_tokens + self.last_completion_tokens
        )
        if self.context_length:
            self.threshold_tokens = int(self.context_length * self.threshold_percent)
        if self._bind():
            try:
                self._client.call(
                    "usage_update",
                    {
                        "session_id": self._session_id,
                        "input_tokens": self.last_prompt_tokens,
                        "context_length": self.context_length,
                    },
                    timeout=30,
                )
            except RuntimeErrorBase:
                log.debug("Magic Context usage-state update failed", exc_info=True)

    def should_compress(self, prompt_tokens: int | None = None) -> bool:
        """Block only at Magic Context's upstream emergency pressure band."""

        if not self._bind() or not self._compaction_enabled:
            return False
        tokens = int(
            self.last_prompt_tokens if prompt_tokens is None else prompt_tokens
        )
        try:
            pressure = self._client.call(
                "pressure_state",
                {
                    "session_id": self._session_id,
                    "input_tokens": tokens,
                    "context_length": self.context_length,
                },
                timeout=30,
            )
        except RuntimeErrorBase:
            return False
        emergency = float(pressure.get("emergency_percentage", 95)) / 100
        self.threshold_percent = emergency
        if self.context_length:
            self.threshold_tokens = int(self.context_length * emergency)
        return bool(pressure.get("should_block"))

    def should_compress_info(
        self, prompt_tokens: int | None = None
    ) -> tuple[bool, str | None]:
        return self.should_compress(prompt_tokens), None

    def has_content_to_compress(self, messages: list[dict[str, Any]]) -> bool:
        meaningful = sum(
            message.get("role") in {"user", "assistant", "tool"}
            for message in messages
        )
        return meaningful > self.protect_last_n + 1

    def _run_historian_pass(
        self,
        client: RuntimeClient,
        *,
        session_id: str,
        project_root: str,
        messages: list[dict[str, Any]],
        boundary_snapshot: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]] | None:
        """Run one upstream historian transaction on an isolated runtime client."""

        if self._complete is None:
            return None
        prepared_started = False
        published_ok = False
        # True when the pass unwound because the waiting Hermes host stopped
        # waiting (cancelled or host budget spent). The abort outcome stays
        # None so the bridge records a benign "aborted" row, not a failure.
        host_stopped_waiting = False
        # Terminal classification handed to the bridge on abort so the shared
        # historian_runs table records why the pass ended. None (plain cancel)
        # lets the bridge default to a benign "aborted" outcome.
        terminal_outcome: dict[str, str] | None = None
        lease_stop = threading.Event()
        # Set by renew_lease on lease loss / renewal failure; publish retries
        # require a healthy lease so they never double-publish against a
        # transaction another harness may have taken over.
        lease_unhealthy = threading.Event()
        lease_thread: threading.Thread | None = None
        try:
            _host_budget.checkpoint()
            client.call(
                "bind",
                {"session_id": session_id, "project_root": project_root},
                timeout=60,
            )
            _host_budget.tick()
            if self._model or self.context_length:
                client.call(
                    "model_update",
                    {
                        "session_id": session_id,
                        "model": self._model,
                        "provider": self._provider,
                        "context_length": self.context_length,
                    },
                    timeout=30,
                )
                _host_budget.tick()
            payload: dict[str, Any] = {
                "session_id": session_id,
                "messages": messages,
                "protect_last_n": self.protect_last_n,
                "history_budget_tokens": self._history_budget_tokens(),
                "holder_id": f"magic-hermes:{uuid.uuid4()}",
            }
            if boundary_snapshot:
                payload["boundary_snapshot"] = boundary_snapshot
            _host_budget.checkpoint()
            prepared = _historian_store_call(
                lambda: client.call("historian_prepare", payload, timeout=60),
                description="prepare",
                before_retry=_host_budget.checkpoint,
            )
            _host_budget.tick()
            if not prepared.get("ready"):
                return None
            prepared_started = True

            def renew_lease() -> None:
                # Upstream renews compartment leases every 60 seconds against
                # a five-minute TTL (module constant so tests can exercise
                # lease-loss races). Keep the same cadence while Hermes owns
                # the slow model call so another harness cannot duplicate the
                # pass. Either failure mode marks the lease unhealthy before
                # returning, which gates publish retries off.
                while not lease_stop.wait(_HISTORIAN_LEASE_RENEW_INTERVAL_SECONDS):
                    try:
                        renewed = client.call(
                            "historian_renew",
                            {"session_id": session_id},
                            timeout=30,
                        )
                        if not renewed.get("renewed"):
                            log.warning(
                                "Magic Context historian lease was lost for %s",
                                session_id,
                            )
                            lease_unhealthy.set()
                            return
                    except Exception:
                        log.warning(
                            "Magic Context historian lease renewal failed for %s",
                            session_id,
                            exc_info=True,
                        )
                        lease_unhealthy.set()
                        return

            def lease_healthy() -> bool:
                return not lease_unhealthy.is_set()

            lease_thread = threading.Thread(
                target=renew_lease,
                name=f"magic-context-historian-lease-{session_id[:12]}",
                daemon=True,
            )
            lease_thread.start()

            historian_timeout = max(
                1.0, float(prepared.get("timeout_ms", 120_000)) / 1000
            )
            _host_budget.checkpoint()
            output = self._complete(
                system_prompt=prepared["system_prompt"],
                prompt=prepared["prompt"],
                task="mc_historian",
                model=prepared.get("model", ""),
                max_tokens=8192,
                timeout=_host_budget.clamp_call_timeout(historian_timeout),
            )
            _host_budget.tick()
            _host_budget.checkpoint()
            published = _historian_store_call(
                lambda: client.call(
                    "historian_publish",
                    {"session_id": session_id, "output": output},
                    timeout=60,
                ),
                description="publish",
                can_retry=lease_healthy,
                before_retry=_host_budget.checkpoint,
            )
            _host_budget.tick()

            if not published.get("ok") and published.get("repair_prompt"):
                _host_budget.checkpoint()
                repaired = self._complete(
                    system_prompt=published["system_prompt"],
                    prompt=published["repair_prompt"],
                    task="mc_historian",
                    model=prepared.get("model", ""),
                    max_tokens=8192,
                    timeout=_host_budget.clamp_call_timeout(historian_timeout),
                )
                _host_budget.tick()
                _host_budget.checkpoint()
                published = _historian_store_call(
                    lambda: client.call(
                        "historian_publish",
                        {"session_id": session_id, "output": repaired},
                        timeout=60,
                    ),
                    description="publish (repair)",
                    can_retry=lease_healthy,
                    before_retry=_host_budget.checkpoint,
                )
                _host_budget.tick()

            if published.get("needs_editor"):
                _host_budget.checkpoint()
                edited = self._complete(
                    system_prompt=published["editor_system_prompt"],
                    prompt=published["editor_prompt"],
                    task="mc_historian",
                    model=prepared.get("model", ""),
                    max_tokens=8192,
                    timeout=_host_budget.clamp_call_timeout(historian_timeout),
                )
                _host_budget.tick()
                _host_budget.checkpoint()
                published = _historian_store_call(
                    lambda: client.call(
                        "historian_publish",
                        {
                            "session_id": session_id,
                            "output": edited,
                            "editor_pass": True,
                        },
                        timeout=60,
                    ),
                    description="publish (editor)",
                    can_retry=lease_healthy,
                    before_retry=_host_budget.checkpoint,
                )
                _host_budget.tick()

            compacted = published.get("messages")
            if published.get("ok"):
                published_ok = True
                with self._historian_lock:
                    self.compression_count += 1
                if isinstance(compacted, list) and compacted:
                    return compacted
                return None
            rejection = str(published.get("error", "unknown validation error"))
            reason = f"historian output rejected: {rejection}"
            terminal_outcome = {
                "status": "failed",
                "reason": reason[:_HISTORIAN_FAILURE_REASON_LIMIT],
            }
            log.warning(
                "Magic Context historian output was rejected: %s",
                rejection,
            )
        except _host_budget.HostBudgetExceeded:
            # The waiting Hermes host stopped waiting (cancelled or budget
            # spent). This is not a connector failure: leave the abort outcome
            # unset so the bridge records a benign "aborted" row.
            host_stopped_waiting = True
            log.warning(
                "Magic Context historian pass stopped within the host "
                "compression budget; transcript is unchanged"
            )
        except Exception as error:
            terminal_outcome = {
                "status": "failed",
                "reason": _historian_failure_reason(error),
            }
            log.warning(
                "Magic Context historian pass failed open; transcript is unchanged",
                exc_info=True,
            )
        finally:
            # Stop lease heartbeats before publishing/abort cleanup tears down
            # the transaction.  Event.wait() makes the normal path wake
            # immediately instead of leaving a daemon thread behind for up to
            # the full 60-second renewal interval.
            lease_stop.set()
            if (
                lease_thread is not None
                and lease_thread.is_alive()
                and lease_thread is not threading.current_thread()
            ):
                lease_thread.join(timeout=1.0)
            if prepared_started and not published_ok:
                abort: dict[str, Any] = {"session_id": session_id}
                if terminal_outcome is not None:
                    abort["outcome"] = terminal_outcome
                if host_stopped_waiting:
                    abort["reason"] = "host budget exceeded"
                try:
                    client.call(
                        "historian_abort",
                        abort,
                        timeout=30,
                    )
                except Exception:
                    log.debug("Magic Context historian abort failed", exc_info=True)
        return None

    def _background_historian(
        self,
        client: RuntimeClient,
        *,
        session_id: str,
        project_root: str,
        messages: list[dict[str, Any]],
        boundary_snapshot: dict[str, Any] | None,
    ) -> None:
        try:
            self._run_historian_pass(
                client,
                session_id=session_id,
                project_root=project_root,
                messages=messages,
                boundary_snapshot=boundary_snapshot,
            )
            try:
                client.call(
                    "maintenance_run",
                    {"session_id": session_id},
                    timeout=120,
                )
            except RuntimeErrorBase:
                log.debug(
                    "Magic Context post-historian maintenance failed",
                    exc_info=True,
                )
        finally:
            client.close()
            current = threading.current_thread()
            with self._historian_lock:
                if self._historian_thread is current:
                    self._historian_thread = None

    def _schedule_historian(
        self,
        messages: list[dict[str, Any]],
        boundary_snapshot: dict[str, Any] | None,
    ) -> bool:
        if self._complete is None:
            return False
        with self._historian_lock:
            if self._historian_thread is not None and self._historian_thread.is_alive():
                return False
            client = copy.deepcopy(self._client)
            worker = threading.Thread(
                target=self._background_historian,
                kwargs={
                    "client": client,
                    "session_id": self._session_id,
                    "project_root": self._project_root,
                    "messages": copy.deepcopy(messages),
                    "boundary_snapshot": copy.deepcopy(boundary_snapshot),
                },
                name=f"magic-context-historian-{self._session_id[:12]}",
                daemon=True,
            )
            self._historian_thread = worker
            worker.start()
        return True

    def _background_maintenance(
        self,
        client: RuntimeClient,
        *,
        session_id: str,
        project_root: str,
    ) -> None:
        try:
            client.call(
                "bind",
                {"session_id": session_id, "project_root": project_root},
                timeout=60,
            )
            client.call(
                "maintenance_run",
                {"session_id": session_id},
                timeout=120,
            )
        except RuntimeErrorBase:
            log.debug("Magic Context background maintenance failed", exc_info=True)
        finally:
            client.close()
            current = threading.current_thread()
            with self._maintenance_lock:
                if self._maintenance_thread is current:
                    self._maintenance_thread = None

    def _schedule_maintenance(self) -> bool:
        with self._maintenance_lock:
            if (
                self._maintenance_thread is not None
                and self._maintenance_thread.is_alive()
            ):
                return False
            client = copy.deepcopy(self._client)
            worker = threading.Thread(
                target=self._background_maintenance,
                kwargs={
                    "client": client,
                    "session_id": self._session_id,
                    "project_root": self._project_root,
                },
                name=f"magic-context-maintenance-{self._session_id[:12]}",
                daemon=True,
            )
            self._maintenance_thread = worker
            worker.start()
        return True

    def _background_dreamer(
        self,
        client: RuntimeClient,
        *,
        session_id: str,
        project_root: str,
    ) -> None:
        try:
            client.call(
                "bind",
                {"session_id": session_id, "project_root": project_root},
                timeout=60,
            )
            result = client.call(
                "dreamer_run_due",
                {"session_id": session_id},
                timeout=60 * 60,
            )
            if result.get("ran"):
                log.debug(
                    "Magic Context Dreamer ran %s due task(s) for %s",
                    result.get("ran"),
                    session_id,
                )
        except RuntimeErrorBase:
            log.debug("Magic Context background Dreamer failed", exc_info=True)
        finally:
            client.close()
            current = threading.current_thread()
            with self._dreamer_lock:
                if self._dreamer_thread is current:
                    self._dreamer_thread = None

    def _schedule_dreamer(self) -> bool:
        with self._dreamer_lock:
            if self._dreamer_thread is not None and self._dreamer_thread.is_alive():
                return False
            client = copy.deepcopy(self._client)
            copied_context = contextvars.copy_context()
            worker = threading.Thread(
                target=lambda: copied_context.run(
                    self._background_dreamer,
                    client,
                    session_id=self._session_id,
                    project_root=self._project_root,
                ),
                name=f"magic-context-dreamer-{self._session_id[:12]}",
                daemon=True,
            )
            self._dreamer_thread = worker
            worker.start()
        return True

    def _render_current_context(
        self, messages: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        try:
            result = self._client.call(
                "render_context",
                {
                    "session_id": self._session_id,
                    "messages": messages,
                    "history_budget_tokens": self._history_budget_tokens(),
                },
                timeout=60,
            )
        except RuntimeErrorBase:
            return messages
        selected = result.get("messages")
        return selected if isinstance(selected, list) and selected else messages

    def compress(
        self,
        messages: list[dict[str, Any]],
        current_tokens: int | None = None,
        focus_topic: str | None = None,
        force: bool = False,
        memory_context: str = "",
    ) -> list[dict[str, Any]]:
        """Hermes compatibility seam for manual or emergency synchronous work."""

        del focus_topic, memory_context
        if not messages or self._complete is None or not self._bind():
            return messages
        if current_tokens is not None and current_tokens > 0:
            self.last_prompt_tokens = int(current_tokens)

        with self._historian_lock:
            running = self._historian_thread
        if running is not None and running.is_alive():
            # Hermes owns this synchronous attempt under a hard deadline; keep
            # the wait bounded and abortable there. Outside Hermes the wait
            # stays unbounded (historical behavior).
            if not _host_budget.wait_for_worker(running):
                log.warning(
                    "Magic Context background historian still running; "
                    "proceeding with the current view within the host budget"
                )
                rendered = self._render_current_context(messages)
                if rendered != messages:
                    return rendered
                return messages
            rendered = self._render_current_context(messages)
            if rendered != messages:
                return rendered

        boundary: dict[str, Any] | None = None
        try:
            decision = self._client.call(
                "historian_decide",
                {"session_id": self._session_id, "messages": messages},
                timeout=60,
            )
            if decision.get("should_fire"):
                candidate = decision.get("boundary_snapshot")
                if isinstance(candidate, dict):
                    boundary = candidate
        except RuntimeErrorBase:
            if not force:
                return messages

        worker_client = copy.deepcopy(self._client)
        try:
            self._run_historian_pass(
                worker_client,
                session_id=self._session_id,
                project_root=self._project_root,
                messages=copy.deepcopy(messages),
                boundary_snapshot=boundary,
            )
        finally:
            worker_client.close()
        return self._render_current_context(messages)

    def select_context(
        self,
        request_messages: list[dict[str, Any]],
        *,
        conversation_messages: list[dict[str, Any]] | None = None,
        incoming_message: dict[str, Any] | None = None,
        budget_tokens: int = 0,
    ) -> list[dict[str, Any]] | None:
        del incoming_message
        if not request_messages or not self._bind():
            return None
        del conversation_messages
        try:
            result = self._client.call(
                "render_context",
                {
                    "session_id": self._session_id,
                    "messages": request_messages,
                    "history_budget_tokens": self._history_budget_tokens(
                        budget_tokens
                    ),
                },
                timeout=30,
            )
        except RuntimeErrorBase:
            log.debug("Magic Context per-turn rendering failed open", exc_info=True)
            return None
        selected = result.get("messages")
        if not isinstance(selected, list):
            return None
        # Magic Context may have tagged or reduced the live tail even when no
        # historian compartments exist yet. Preserve Hermes' no-op/cache path
        # only when the upstream renderer returned an identical request.
        return None if selected == request_messages else selected

    def on_turn_complete(
        self,
        messages: list[dict[str, Any]],
        usage: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        del kwargs
        if not messages or not self._bind():
            return
        # update_from_response() is the normal Hermes rail, but preserve correct
        # scheduling when a host surface supplies usage only to this hook.
        if usage and not self.last_prompt_tokens:
            self.update_from_response(usage)
        try:
            self._client.call(
                "observe",
                {"session_id": self._session_id, "messages": messages},
                timeout=30,
            )
            decision = self._client.call(
                "historian_decide",
                {"session_id": self._session_id, "messages": messages},
                timeout=60,
            )
        except RuntimeErrorBase:
            log.debug("Magic Context turn observation/scheduling failed", exc_info=True)
            return

        historian_scheduled = False
        if decision.get("should_fire"):
            boundary = decision.get("boundary_snapshot")
            if boundary is not None and not isinstance(boundary, dict):
                boundary = None
            historian_scheduled = self._schedule_historian(messages, boundary)
            if historian_scheduled:
                log.debug(
                    "Magic Context historian scheduled for session %s (%s)",
                    self._session_id,
                    decision.get("reason", "upstream-trigger"),
                )

        # A historian worker runs maintenance after publish so new compartments
        # are eligible for embedding immediately. Otherwise run the same
        # upstream Git/embedding maintenance in its own background worker.
        if not historian_scheduled:
            self._schedule_maintenance()

        # Dreamer due-times/gates/leases/retries remain entirely upstream. The
        # copied ContextVar preserves Hermes' public active-parent capability for
        # any due task that needs a real tool-using child agent.
        self._schedule_dreamer()

    def on_session_start(self, session_id: str, **kwargs: Any) -> None:
        self._session_id = str(session_id)
        root = kwargs.get("project_root") or kwargs.get("cwd")
        self._project_root = (
            str(Path(root).resolve()) if root else _resolve_host_project_root()
        )
        self._bound_identity = None
        self._bound_generation = -1
        if self._session_route is not None:
            self._session_route(self._session_id, self._project_root)
        if self._bind():
            log.info(
                "Magic Context engine active for Hermes session %s",
                self._session_id,
            )

    def on_session_end(
        self, session_id: str, messages: list[dict[str, Any]]
    ) -> None:
        if session_id:
            self._session_id = str(session_id)

        # Upstream Pi gives in-flight historian/dreamer work a bounded 5-second
        # shutdown drain. Match that behavior so short-lived Hermes CLI
        # processes do not instantly kill a just-scheduled daemon worker while
        # also never wedging session shutdown on a slow auxiliary model.
        with self._historian_lock:
            historian = self._historian_thread
        if (
            historian is not None
            and historian.is_alive()
            and historian is not threading.current_thread()
        ):
            historian.join(timeout=5.0)

        with self._maintenance_lock:
            maintenance = self._maintenance_thread
        if (
            maintenance is not None
            and maintenance.is_alive()
            and maintenance is not threading.current_thread()
        ):
            maintenance.join(timeout=5.0)

        with self._dreamer_lock:
            dreamer = self._dreamer_thread
        if (
            dreamer is not None
            and dreamer.is_alive()
            and dreamer is not threading.current_thread()
        ):
            dreamer.join(timeout=5.0)

        if messages and self._bind():
            try:
                self._client.call(
                    "observe",
                    {"session_id": self._session_id, "messages": messages},
                    timeout=30,
                )
            except Exception:
                log.debug("Magic Context session finalization failed", exc_info=True)
        self._client.close()
        self._bound_identity = None
        self._bound_generation = -1
        if self._session_route is not None:
            self._session_route(self._session_id, None)

    def on_session_reset(self) -> None:
        try:
            super().on_session_reset()
        except AttributeError:
            self.last_prompt_tokens = 0
            self.last_completion_tokens = 0
            self.last_total_tokens = 0
            self.compression_count = 0
        self._client.close()
        self._session_id = "magic-hermes-bootstrap"
        self._bound_identity = None
        self._bound_generation = -1

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        self._bind()
        return list(self._tool_schemas)

    def handle_tool_call(
        self, name: str, args: dict[str, Any], **kwargs: Any
    ) -> str:
        if not self._bind():
            return json.dumps({"error": "Magic Context runtime is unavailable"})
        try:
            return self._call_engine_tool(name, args, kwargs)
        except RuntimeErrorBase as exc:
            if "Session is not bound" not in str(exc):
                return json.dumps({"error": str(exc)})
            # The sidecar was replaced between bind and this call (idle reap,
            # crash). Generation tracking already re-binds on the next
            # _bind(); retry once here so the tool call still lands (issue
            # #53 — previously this surfaced to the model and armed the
            # 30s failure cooldown).
            self._bound_generation = -1
            if not self._bind():
                return json.dumps({"error": "Magic Context runtime is unavailable"})
            try:
                return self._call_engine_tool(name, args, kwargs)
            except RuntimeErrorBase as retry_exc:
                return json.dumps({"error": str(retry_exc)})

    def _call_engine_tool(
        self, name: str, args: dict[str, Any], kwargs: dict[str, Any]
    ) -> str:
        result = self._client.call(
            "tool",
            {
                "session_id": self._session_id,
                "name": name,
                "arguments": args,
                "messages": kwargs.get("messages") or [],
            },
            timeout=60,
        )
        payload: dict[str, Any] = {"content": result.get("text", "")}
        if result.get("is_error"):
            payload["error"] = True
        return json.dumps(payload)


__all__ = ["MagicContextEngine"]
