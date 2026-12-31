import os
import uuid
import logging
import json
import asyncio
import functools
import time
from queue import Queue, Empty
from threading import Thread
import threading
from typing import AsyncGenerator, Generator, Dict, Any
from datetime import datetime, timezone

from src.backend.crew_ai.crew import run_crew, extract_url_from_query, NoSiteNamedError
from src.backend.crew_ai.element_identification import not_found_lines, not_found_notice, words_to_demand
from src.backend.crew_ai.llm_provider_routing import resolve_model_string
from src.backend.crew_ai.robot_code_normalizer import (
    demanded_words,
    insert_change_waits,
    note_page_counts,
    remove_change_waits,
    remove_row_click_guard,
    remove_tab_switches,
    typed_secret_names,
    warn_missing_option_locators,
)
from src.backend.auth.jwt_utils import is_validated_admin
from src.backend.runner_exec import client as runner_exec_client
from src.backend.services.dryrun_service import extract_and_normalize_robot_code, validate_and_repair
from src.backend.config.logging_config import EMOJI, bind_workflow_context
from src.backend.core.observability import create_workflow_span
from src.backend.core.temp_metrics_storage import get_temp_metrics_storage
from src.backend.core.workflow_metrics import (
    get_workflow_metrics_collector,
    WorkflowMetrics,
    calculate_crewai_cost
)
from src.backend.core.run_registry import get_run_registry
from src.backend.core.artifact_store import get_artifact_store
from src.backend.core.provider_errors import friendly_provider_error, friendly_setup_error
from src.backend.core.failure_sentences import failure_sentence, first_failure_message
from src.backend.core.secret_redaction import redact_secrets
from src.backend.core.secret_scrub import is_planted, mask_values
from src.backend.auth.secrets import (
    SecretsUnavailable, get_values, org_of, secret_names_in_code, secret_names_in_query,
)
from cryptography.fernet import InvalidToken
from src.backend.services.report_inliner import inline_report_screenshots
from src.backend.core.config import settings


# ---------------------------------------------------------------------------
# Learning System — import singleton from registry
# ---------------------------------------------------------------------------

from src.backend.crew_ai.optimization.learning_registry import get_feedback_loop
from src.backend.crew_ai.optimization.execution_memory import ExecutionRecord

# Hint metadata cache — bridges generation phase (crew.py) and execution phase
# (_process_learning_record). Keyed by workflow_id, consumed via .pop() in
# _process_learning_record().
#
# Leak mitigation: entries are timestamped on write. _store_hint_metadata() evicts
# entries older than _HINT_CACHE_TTL_SECONDS and caps total size at _HINT_CACHE_MAX_SIZE
# before inserting, so generate-only flows (no subsequent execution) cannot grow the
# cache indefinitely.
_hint_metadata_cache: Dict[str, dict] = {}
_HINT_CACHE_TTL_SECONDS = 3600   # 1 hour — enough to cover any realistic generate→execute gap
_HINT_CACHE_MAX_SIZE = 500       # hard ceiling independent of TTL

# Active workflow tracking — prevents accepting more workflows than the server can handle.
# Counter + lock pattern. Incremented when a workflow SSE stream starts, decremented
# in the finally block when it ends (regardless of success/failure/exception).
_active_workflow_count = 0
_active_workflow_lock = threading.Lock()

# Run ids with an execution in flight in THIS process. A job outlives its
# response (_detached), so a client whose stream dropped can re-post the same
# id while the first run is still going; the second container would
# force-remove the first one's. Per-process, like the slot counter.
_executing_run_ids: set[str] = set()
_executing_run_ids_lock = threading.Lock()


def _try_claim_run_id(run_id: str) -> bool:
    """Claim run_id for one execution; False when one is already in flight."""
    with _executing_run_ids_lock:
        if run_id in _executing_run_ids:
            return False
        _executing_run_ids.add(run_id)
        return True


def _release_run_id(run_id: str) -> None:
    with _executing_run_ids_lock:
        _executing_run_ids.discard(run_id)

# Belt-and-suspenders lock for _hint_metadata_cache.
# Individual dict operations are atomic under CPython's GIL, but explicit locking
# makes the thread-safety guarantee portable across Python implementations.
_hint_metadata_lock = threading.Lock()


def _acquire_workflow_slot() -> bool:
    """Try to acquire a workflow slot. Returns False if at capacity."""
    global _active_workflow_count
    with _active_workflow_lock:
        if _active_workflow_count >= settings.MAX_CONCURRENT_WORKFLOWS:
            return False
        _active_workflow_count += 1
        return True


def _release_workflow_slot():
    """Release a workflow slot. Always called from a finally block after a successful acquire."""
    global _active_workflow_count
    with _active_workflow_lock:
        _active_workflow_count = max(0, _active_workflow_count - 1)


class _SlotReleaser:
    """Release a workflow slot exactly once, when all participants finish.

    A countdown latch: each participant calls done() once, and the slot is
    released when the count reaches zero. participant_count is the number of
    distinct finishers — two (generator + background workflow thread) for the
    generate flows, one (generator only) for the execute-only flow. If
    Thread.start() raises before the thread runs, call done() once for the
    thread's share so the generator's own done() still reaches zero.

    done() is idempotent once the slot is released: a caller may release the
    slot early (the moment user-facing work is done) and still call done()
    again from a finally block as a guaranteed fallback.
    """

    __slots__ = ("_count", "_lock")

    def __init__(self, participant_count: int = 2) -> None:
        self._count = participant_count
        self._lock = threading.Lock()

    def done(self) -> None:
        """Signal one participant finished; release the slot when all are done.

        No-op once the slot has been released, so over-calling is safe.
        Thread-safe.
        """
        with self._lock:
            if self._count <= 0:
                return
            self._count -= 1
            if self._count == 0:
                _release_workflow_slot()


def get_active_workflow_count() -> int:
    """Get the current number of active workflows. Used by health endpoints."""
    with _active_workflow_lock:
        return _active_workflow_count


# What the user reads when our own test stays broken: no error text, no Robot words (owner, 2026-12-29).
_NOT_FINISHED_MESSAGE = "We could not finish this test. Please try again."


def _safe_delete_temp_metrics(workflow_id: str) -> None:
    """Delete the temp metrics file for a workflow, swallowing all errors.

    Called from every exit path in run_agentic_workflow() — success, validation
    failure, parse error, and unexpected exception — so the file is never orphaned.
    """
    try:
        get_temp_metrics_storage().delete_temp_file(workflow_id)
    except Exception as e:
        logging.debug("Temp metrics cleanup failed for %s (non-blocking): %s", workflow_id, e)


def _browser_use_cost(browser_metrics: dict, model_provider: str, model_name: str) -> float:
    """browser-service's cost for its browser-use calls, or our own price for them when it reports $0 (bs #32).

    browser-use prices its calls from its own download of LiteLLM's list and reports $0 when that download fails or
    lacks the model. Price the same tokens with browser-use's formula on the base prices in LiteLLM's table (the live
    list, or the pin ensure_model_entry added). Never litellm.cost_per_token: it tiers the run's SUMMED tokens.
    """
    cost = browser_metrics.get('actual_cost', 0.0)
    if cost or not browser_metrics.get('tokens', 0):
        return cost
    prompt = browser_metrics.get('input_tokens', 0)  # includes the cached ones
    cached = browser_metrics.get('cached_tokens', 0)
    completion = browser_metrics.get('output_tokens', 0)
    try:
        import litellm
        model = resolve_model_string(model_provider, model_name)
        info = litellm.get_model_info(model=model)
        cost = ((prompt - cached) * (info.get('input_cost_per_token') or 0.0)
                + cached * (info.get('cache_read_input_token_cost') or 0.0)
                + completion * (info.get('output_cost_per_token') or 0.0))
    except Exception as e:
        logging.warning("browser-use cost lookup failed for model=%s (%s prompt / %s cached / %s completion tokens "
                        "reported at $0): %s", model_name, prompt, cached, completion, e)
        return 0.0
    logging.warning("browser-use reported $0 for model=%s (%s prompt / %s cached / %s completion tokens); priced from "
                    "LiteLLM's model table instead: $%.8f", model, prompt, cached, completion, cost)
    return cost


def _safe_evict_hint_metadata(workflow_id: str) -> None:
    """Remove the hint metadata cache entry for a workflow, swallowing all errors.

    Called from every error exit path in run_agentic_workflow() where
    _process_learning_record() will NOT be called (validation failure, parse error,
    unexpected exception). Without this call the entry leaks indefinitely because
    _process_learning_record() is the only other consumer that pops it.

    On the success path _process_learning_record() pops the entry itself — do NOT
    call this function there to avoid a redundant double-pop.
    """
    try:
        with _hint_metadata_lock:
            _hint_metadata_cache.pop(workflow_id, None)
    except Exception as e:
        logging.debug("Hint metadata eviction failed for %s (non-blocking): %s", workflow_id, e)


def _store_hint_metadata(workflow_id: str, hint_metadata: dict) -> None:
    """Write hint metadata to the cache, evicting stale and excess entries first.

    Entries are timestamped on write. Before inserting, entries older than
    _HINT_CACHE_TTL_SECONDS are purged, and if the cache still exceeds
    _HINT_CACHE_MAX_SIZE the oldest entries are removed until it fits.
    This prevents unbounded growth from generate-only flows that never
    reach _process_learning_record() or _safe_evict_hint_metadata().
    """
    try:
        now = datetime.now(tz=timezone.utc).timestamp()
        with _hint_metadata_lock:
            # Evict TTL-expired entries
            expired = [
                wid for wid, entry in _hint_metadata_cache.items()
                if now - entry.get("_stored_at", now) > _HINT_CACHE_TTL_SECONDS
            ]
            for wid in expired:
                del _hint_metadata_cache[wid]
                logging.debug("hint_metadata_cache: evicted expired entry %s", wid)

            # Evict oldest entries if still over size cap
            overflow = len(_hint_metadata_cache) - _HINT_CACHE_MAX_SIZE + 1
            if overflow > 0:
                oldest = sorted(
                    _hint_metadata_cache.keys(),
                    key=lambda wid: _hint_metadata_cache[wid].get("_stored_at", 0),
                )[:overflow]
                for wid in oldest:
                    del _hint_metadata_cache[wid]
                    logging.info("hint_metadata_cache: evicted oldest entry %s (size cap)", wid)

            _hint_metadata_cache[workflow_id] = {**hint_metadata, "_stored_at": now}
    except Exception as e:
        logging.debug("Hint metadata store failed for %s (non-blocking): %s", workflow_id, e)


def _build_standalone_attribution_prompt(
    working_code: str,
    active_hints: list,
    domain: str | None = None,
    url: str | None = None,
    user_query: str | None = None,
) -> str:
    """Standalone (first-pass) usage-attribution prompt — Part 2.

    Used when a test PASSES on its first attempt (no prior failing version). The
    LLM decides, per injected hint, whether its advice is reflected in the
    passing code (`used`) or not (`unused`). No `harmful` bucket — that needs a
    v1->v2 diff (see _build_merged_attribution_prompt).

    Hints are rendered id+text only (no historical counters): usage is a
    code-presence judgment, and showing a hint's own success history would bias
    the model toward crediting it — a self-reinforcing loop this system exists to
    avoid. Strong-history protection lives in code (the flag-core guard), not here.

    Response shape consumed by fire_usage_attribution:
        {"used": [<id>, ...], "unused": [<id>, ...]}
    """
    from src.backend.crew_ai.optimization.conflict_detection import _build_context_prefix

    hint_lines = "\n".join(
        f"  [{h['id']}] {h['feedback_text']}" for h in active_hints
    )
    context_prefix = _build_context_prefix(domain, url, user_query)

    return (
        "You are the usage-attribution component of an adaptive test automation "
        "learning system.\n\n"
        "This system auto-generates Robot Framework test code. To guide it, we inject "
        "HINTS — short pieces of free-form English feedback that past users left "
        "(e.g. \"on this site, wait for elements to be visible before clicking\" or "
        "\"prefer data-testid locators\"). They are guidance, not code to copy. The "
        "hints below were given to the agents that produced the PASSING code shown.\n\n"
        "Your job: for EACH hint, decide whether that hint's GUIDANCE actually shaped "
        "the passing code.\n\n"
        f"{context_prefix}\n"
        "PASSING CODE (auto-generated, passed against the real system):\n"
        "```\n"
        f"{working_code.strip()}\n"
        "```\n\n"
        "INJECTED HINTS — the number in brackets is the hint's unique ID; echo it exactly:\n"
        f"{hint_lines}\n\n"
        "Classify each hint as exactly one of:\n"
        "  - \"used\"   — the hint's specific advice is clearly reflected in the passing "
        "code: a locator strategy, keyword, wait, value, assertion, or structure it "
        "recommended is present because of it.\n"
        "  - \"unused\" — the hint was injected but its advice is NOT reflected (the code "
        "passed without needing it, e.g. the advice did not apply to this test).\n\n"
        "Rules:\n"
        "  - Judge whether the ADVICE is present in spirit — not whether the hint's exact "
        "words appear. \"wait for visibility\" is used if the code waits for visibility, "
        "in any wording.\n"
        "  - Do not credit a hint for something the code would have done anyway, "
        "unconnected to the advice.\n"
        "  - If you genuinely cannot tell for a hint, OMIT it from both lists. Omitting is "
        "the safe choice — it records no signal for that hint.\n"
        "  - Put each hint id in at most one list.\n\n"
        "EXAMPLES (format only — do not answer these):\n"
        "  Hint [7] \"page loads slowly — wait for the element to be visible before clicking.\"\n"
        "    Code: Wait For Elements State  css=#go  visible  /  Click  css=#go\n"
        "    -> used.\n"
        "  Hint [12] \"prefer data-testid attributes for locators.\"\n"
        "    Code: Click  id=submit   (an id locator, no data-testid anywhere)\n"
        "    -> unused.\n\n"
        "Respond with ONLY valid JSON, nothing else:\n"
        '{"used": [<int>, ...], "unused": [<int>, ...]}'
    )


def _build_merged_attribution_prompt(
    failed_code: str,
    working_code: str,
    active_hints: list,
    domain: str | None = None,
    url: str | None = None,
    user_query: str | None = None,
) -> str:
    """Merged Case-B usage-attribution prompt — Part 2 (replaces the former
    Trigger-1 conflict prompt; one LLM call now yields credit AND harm-flag).

    Used when a previously-FAILED workflow re-runs with developer-edited code and
    PASSES. The LLM sees v1 (failed, hint-influenced) and v2 (passed) and sorts
    each injected hint into used / harmful / unused. Because credit and flagging
    come from the SAME judgment over the SAME v1/v2 pair, they cannot contradict.

    Hints are rendered id+text only (no counters) — same anti-bias rationale as
    the standalone prompt; strong-history protection is enforced in code.

    Response shape consumed by fire_usage_attribution:
        {"used": [<id>, ...],
         "harmful": [{"id": <int>, "reason": "<hint-specific>"}, ...],
         "unused": [<id>, ...]}
    """
    from src.backend.crew_ai.optimization.conflict_detection import _build_context_prefix

    hint_lines = "\n".join(
        f"  [{h['id']}] {h['feedback_text']}" for h in active_hints
    )
    context_prefix = _build_context_prefix(domain, url, user_query)

    return (
        "You are the usage-attribution component of an adaptive test automation "
        "learning system.\n\n"
        "This system auto-generates Robot Framework test code, guided by HINTS — short "
        "pieces of free-form English feedback from past users (guidance, not code to "
        "copy). The hints below were injected when v1 (the FAILED code) was generated. A "
        "developer then manually corrected it into v2, which PASSED. By comparing v1 and "
        "v2 you can see which hints helped, which were irrelevant, and which actively "
        "caused the failure.\n\n"
        "Your job: sort EACH hint into exactly one of used / harmful / unused.\n\n"
        f"{context_prefix}\n"
        "FAILED CODE (v1 — auto-generated using the injected hints, did not pass):\n"
        "```\n"
        f"{failed_code.strip()}\n"
        "```\n\n"
        "CORRECTED CODE (v2 — developer's manual fix, passed against the real system):\n"
        "```\n"
        f"{working_code.strip()}\n"
        "```\n\n"
        "INJECTED HINTS — the number in brackets is the hint's unique ID; echo it exactly:\n"
        f"{hint_lines}\n\n"
        "Classify each hint as exactly one of:\n"
        "  - \"used\"    — the hint's advice is reflected in the PASSING v2 code (it helped).\n"
        "  - \"harmful\" — the hint's advice is reflected in v1, the developer REMOVED or "
        "REPLACED it in v2, AND you are confident that advice was causally responsible for "
        "the failure. Give a short reason specific to THIS hint. (Marking a hint harmful "
        "suspends it from future tests.)\n"
        "  - \"unused\"  — injected but its advice is not reflected in v2 and it is not "
        "harmful (e.g. the advice did not apply to this test).\n\n"
        "Rules:\n"
        "  - Judge the ADVICE in spirit, not literal wording.\n"
        "  - \"harmful\" requires ALL of: the advice was actually followed in v1; v2 "
        "deliberately did it differently; and that change is what fixed the failure. Advice "
        "present in BOTH v1 and v2 is NOT harmful (the fix was elsewhere). Advice not "
        "present in v1 is NOT harmful.\n"
        "  - Be conservative with \"harmful\": preservation is safer. A hint wrongly kept is "
        "gradually downscored by future runs; a hint wrongly marked harmful loses its "
        "learning with no automatic recovery. Only mark harmful when confident and able to "
        "give a hint-specific reason. Generic reasons that could apply to many hints are "
        "not acceptable — omit instead.\n"
        "  - If you genuinely cannot tell for a hint, OMIT it entirely (no signal).\n"
        "  - Put each hint id in at most one list.\n\n"
        "EXAMPLES (format only — do not answer these):\n"
        "  Hint [17] \"wait for elements to be visible before clicking dynamic elements.\"\n"
        "    v1 (failed): Wait For Elements State  css=#submit  visible  /  Click  css=#submit\n"
        "    v2 (passed): Wait For Elements State  css=#submit  stable   /  Click  css=#submit\n"
        "    -> harmful. reason: \"advised waiting for 'visible', but the element was visible "
        "yet not ready; v2 fixed it by waiting for 'stable'.\"\n"
        "  Hint [22] \"use data-testid attributes for locators.\"\n"
        "    v1: Click  css=[data-testid=\"login\"]   (failed for an unrelated reason)\n"
        "    v2: Click  css=[data-testid=\"login\"]    (same locator; fix was a wait added elsewhere)\n"
        "    -> used (advice is in the passing v2 code; the failure was unrelated).\n"
        "  Hint [44] \"use Select Options By for native <select> dropdowns.\"\n"
        "    v1 and v2: neither touches a dropdown (this test has none).\n"
        "    -> unused.\n\n"
        "Respond with ONLY valid JSON, nothing else:\n"
        '{"used": [<int>, ...], '
        '"harmful": [{"id": <int>, "reason": "<specific to this hint>"}, ...], '
        '"unused": [<int>, ...]}'
    )


def _process_learning_record(
    run_id: str, user_query: str, robot_code: str, result: dict
) -> tuple[ExecutionRecord | None, str] | None:
    """Store this run's execution record and route it to the learning engines.

    The fast half of learning. Runs the moment the result SSE has been sent, so
    the record is queued for the writer thread while the artifacts are still
    being written — a feedback POST arriving milliseconds after the result then
    finds the row instead of racing it.

    Non-blocking: failures are logged and swallowed so the main
    pipeline is never affected.

    Guard: skips learning when user_query is empty (paste-and-execute).
    Empty queries pollute the execution embeddings and give hint retrieval
    nothing to match on — garbage in, garbage out.

    Returns (pre_run_record, injected_hint_ids_json) for
    _process_learning_attribution, or None when nothing was recorded — in which
    case the attribution half must not run. Both values are handed on rather
    than re-read there because neither survives: the hint metadata cache is
    consumed with a destructive .pop(), and pre_run_record is the state of the
    row BEFORE this run's own store overwrote it.
    """
    try:
        feedback_loop = get_feedback_loop()
        if feedback_loop is None:
            return

        # Guard: skip learning when no user query (paste-and-execute)
        if not user_query or not user_query.strip():
            logging.info(
                "⏭️ Skipping learning for %s — no user query "
                "(paste-and-execute mode)", run_id,
            )
            return

        test_status = result.get('test_status', 'unknown')
        output_xml_path = result.get('output_xml_path')
        _exit_code = result.get('exit_code')
        url = extract_url_from_query(user_query) if user_query else None

        # Retrieve and consume hint metadata stored during generation phase.
        # Strip _stored_at (internal timestamp added by _store_hint_metadata)
        # then iterate hint_meta["agents"] — homogeneous dict of
        # {count, available, sources}, no isinstance guard needed.
        with _hint_metadata_lock:
            hint_meta = _hint_metadata_cache.pop(run_id, {})
        hint_meta.pop("_stored_at", None)
        _agents = hint_meta.get("agents", {})
        hints_injected = sum(d.get("count", 0) for d in _agents.values())
        hints_available = sum(d.get("available", d.get("count", 0)) for d in _agents.values())
        all_sources = []
        for d in _agents.values():
            all_sources.extend(d.get("sources", []))
        nl_injected_ids = hint_meta.get("nl_injected_ids", [])
        injected_hint_ids_json = json.dumps(nl_injected_ids)
        # R7 holdout flag — crew.py sets this on hint_metadata when the
        # holdout coin suppressed otherwise-available hints for this run.
        was_holdout = hint_meta.get("was_holdout", False)

        # Always fetch the pre-run record — DB is authoritative and restart-safe
        # for is_first_attempt. pre_run_record is None when this is the first
        # execution of this workflow_id.
        # DEPENDENCY: failed re-runs do not overwrite the DB record (IntegrityError
        # re-raise in _store_relational). Do not remove that behaviour without
        # revisiting this.
        pre_run_record = None
        try:
            pre_run_record = feedback_loop.execution_memory.get(run_id)
        except Exception as e:
            logging.warning(
                "[LEARNING:TRIGGER1] pre-process lookup failed (non-blocking): %s",
                e,
            )

        is_first_attempt = (pre_run_record is None)

        # Re-run after edit: _hint_metadata_cache was consumed by the v1
        # _process_learning_record call (.pop is destructive), so nl_injected_ids
        # defaulted to []. Recover the original generation-time hint IDs from
        # the DB — Schema v10 preserves execution_records.injected_hint_ids
        # across _update_to_passing_state. Without this, the re-run pass would
        # see injected_hint_ids='[]', the attribution gate below would skip, and
        # the hints actually injected at v1 would never be credited on the pass.
        if (
            not nl_injected_ids
            and pre_run_record is not None
            and pre_run_record.injected_hint_ids
        ):
            injected_hint_ids_json = pre_run_record.injected_hint_ids
            logging.info(
                "[LEARNING] %s: recovered injected_hint_ids=%s from DB "
                "(hint metadata cache consumed by prior run)",
                run_id, injected_hint_ids_json,
            )

        try:
            from src.backend.core.run_registry import get_run_registry
            _run_org_id = get_run_registry().get_run_owner(run_id).org_id
        except Exception:
            _run_org_id = None

        feedback_loop.process_execution(
            workflow_id=run_id,
            user_query=user_query or "",
            url=url or "",
            robot_code=robot_code,
            test_status=test_status,
            output_xml_path=output_xml_path,
            metrics=None,  # execution-only mode — no LLM metrics
            is_first_attempt=is_first_attempt,
            hints_available=hints_available,
            hints_injected=hints_injected,
            hint_sources=all_sources,
            injected_hint_ids=injected_hint_ids_json,
            was_holdout=was_holdout,
            org_id=_run_org_id,
        )

        # N3 (F2d): persist the reconciled selection trace on the writer thread.
        # Queued AFTER store(record) and BEFORE attribution so the later
        # apply_hint_attribution UPDATE (F2e) finds the rows (one FIFO queue).
        # Best-effort observability, gated by HINT_TRACE_ENABLED; runs on every
        # outcome (selection happens regardless of pass/fail).
        selection_trace = hint_meta.get("selection_trace")
        if selection_trace and settings.HINT_TRACE_ENABLED:
            feedback_loop.write_queue.submit(
                feedback_loop.execution_memory.store_hint_workflow_trace,
                run_id, selection_trace,
            )

        logging.info(f"✅ Learning system processed execution {run_id}")
        return (pre_run_record, injected_hint_ids_json)
    except Exception as e:
        logging.warning(f"⚠️ Learning system error (non-blocking): {e}")
        return None


def _process_learning_attribution(
    run_id: str,
    user_query: str,
    robot_code: str,
    result: dict,
    pre_run_record,
    injected_hint_ids_json: str,
) -> None:
    """Credit the hints this run actually used — the slow half of learning.

    Runs after persist_run: fire_usage_attribution makes a 5-30s LLM call on the
    calling thread, and putting it ahead of persistence would delay a durable
    report by that long. A client disconnect no longer stops this (the job is
    detached); only the server stopping between the two halves loses the
    credits but keeps the record — hint_attribution_done stays 0, so a later
    re-execution can still credit them.

    pre_run_record and injected_hint_ids_json come from
    _process_learning_record and must NOT be re-read here. By the time this runs
    the writer thread may already have stored this run's own record, so a fresh
    execution_memory.get() would return the row this run just wrote rather than
    the one that preceded it — and the hint metadata cache has been popped.

    Non-blocking: failures are logged and swallowed so the main
    pipeline is never affected.
    """
    try:
        feedback_loop = get_feedback_loop()
        if feedback_loop is None:
            return

        test_status = result.get('test_status', 'unknown')
        url = extract_url_from_query(user_query) if user_query else None

        # NL-hint usage attribution (Part 2): on a passing run with NL hints
        # injected, credit only the hints actually used in the code via one LLM
        # judgment per workflow. Replaces the old all-injected crediting AND
        # merges the former Trigger-1 conflict check in as the Case-B branch.
        #
        # F3 gate: injected_hint_ids_json is a JSON STRING — parse it. Evaluate
        # `pre_run_record is None` FIRST in the once-guard disjunct (on a first
        # pass pre_run_record is None, so pre_run_record.hint_attribution_done
        # would AttributeError). The atomic claim inside apply_hint_attribution
        # is the authoritative once-guard; this gate is only a cost early-out
        # (skip the LLM on an already-credited passing re-run). NO circuit-breaker
        # check — attribution must never touch the shared breaker (R-M1).
        try:
            _ids = json.loads(injected_hint_ids_json)
        except (json.JSONDecodeError, TypeError, ValueError):
            logging.warning(
                "[LEARNING] %s: malformed injected_hint_ids %r — skipping attribution",
                run_id, injected_hint_ids_json,
            )
            _ids = None
        if (
            test_status == "passed"
            and isinstance(_ids, list) and len(_ids) > 0
            and (pre_run_record is None or not pre_run_record.hint_attribution_done)
            and feedback_loop.nl_engine is not None
        ):
            # Evaluated last, so a run without hints never pays for the checker.
            # A hollow pass is no evidence a hint was used: no judgment, no credit,
            # and hint_attribution_done stays 0 for a later clean pass (issue #132).
            from src.backend.crew_ai.optimization.feedback_loop import hollow_pass_shapes
            hollow = hollow_pass_shapes(robot_code, user_query)
            if hollow:
                logging.info(
                    "[LEARNING] %s: hollow pass (%s) — hint usage not judged",
                    run_id, ", ".join(sorted(hollow)),
                )
                return
            from src.backend.crew_ai.optimization.learning_config import extract_domain
            from src.backend.crew_ai.optimization.conflict_detection import (
                fire_usage_attribution,
            )

            # Case B (merged): a previously-FAILED workflow now passes with
            # developer-edited code → one judgment sorts each hint into used /
            # harmful / unused over the v1->v2 diff. Otherwise standalone
            # (used / unused; no v1 to diff against).
            is_case_b = (
                pre_run_record is not None
                and pre_run_record.test_status == "failed"
                and pre_run_record.robot_code
                and robot_code
                and pre_run_record.robot_code.strip() != robot_code.strip()
            )
            domain = extract_domain(url) if url else None
            if is_case_b:
                _failed_code = pre_run_record.robot_code
                prompt_builder = lambda active_hints: _build_merged_attribution_prompt(
                    _failed_code, robot_code, active_hints,
                    domain=domain, url=url, user_query=user_query,
                )
            else:
                prompt_builder = lambda active_hints: _build_standalone_attribution_prompt(
                    robot_code, active_hints,
                    domain=domain, url=url, user_query=user_query,
                )
            fire_usage_attribution(
                feedback_loop=feedback_loop,
                workflow_id=run_id,
                domain=domain,
                url=url,
                feedback_text=None,
                injected_hint_ids=injected_hint_ids_json,
                case_b=is_case_b,
                prompt_builder=prompt_builder,
            )

    except Exception as e:
        logging.warning(f"⚠️ Learning attribution error (non-blocking): {e}")


def run_agentic_workflow(natural_language_query: str, model_provider: str, model_name: str, progress_queue: Queue = None, org_id: str | None = None, user_id: str | None = None) -> Generator[Dict[str, Any], None, None]:
    """
    Orchestrates the CrewAI workflow to generate Robot Framework code,
    yielding progress updates and the final code.

    Architecture Note:
    - VisionLocatorService was removed during Phase 3 of codebase cleanup as it was
      explicitly disabled and replaced by CrewAI agents with BatchBrowserUseTool.
    - All locator finding is now handled by CrewAI agents in a unified session,
      providing better context awareness and intelligent popup handling.
    - This approach improved first-run success rate from 60% to 90%+.
    
    Args:
        natural_language_query: User's test description
        model_provider: "local", "gemini", "vertex" or "openrouter"
        model_name: Model identifier
    """
    logging.info("--- Starting CrewAI Workflow with Vision Integration ---")

    # Generate unique workflow ID for metrics tracking
    workflow_id = str(uuid.uuid4())
    logging.info(f"🆔 Workflow ID: {workflow_id}")

    # Wall clock for the whole run. Deliberately NOT execution_time, which is
    # browser_metrics['execution_time'] — the browser-use figure this function
    # passes straight through and which excludes both crew kickoffs and the gate.
    _t0 = time.monotonic()

    # Bind workflow context so all subsequent log entries include workflow_id
    # without modifying any individual log call sites.
    bind_workflow_context(
        workflow_id=workflow_id,
        model_provider=model_provider,
        model_name=model_name,
        library_type=settings.ROBOT_LIBRARY,
        org_id=org_id,
        user_id=user_id,
    )

    # Start with welcome message. Carries workflow_id so the caller can open a
    # history row immediately: this is the only event guaranteed to be emitted
    # before anything can fail, so a run that dies mid-flight is still
    # attributable to an id.
    yield {"status": "running", "message": f"{EMOJI['start']} Starting test generation...",
           "progress": 0, "workflow_id": workflow_id}

    if model_provider == "gemini":
        if not os.getenv("GEMINI_API_KEY"):
            logging.error("Orchestrator: GEMINI_API_KEY not found for gemini provider.")
            yield {"status": "error", "message": "GEMINI_API_KEY not found.",
                   "workflow_id": workflow_id}
            return

    elif model_provider == "openrouter":
        if not os.getenv("OPENROUTER_API_KEY"):
            logging.error("Orchestrator: OPENROUTER_API_KEY not found for openrouter provider.")
            yield {"status": "error", "message": "OPENROUTER_API_KEY not found.",
                   "workflow_id": workflow_id}
            return

    elif model_provider == "vertex":
        creds_path = os.getenv("VERTEXAI_CREDENTIALS")
        if not creds_path:
            logging.error("Orchestrator: VERTEXAI_CREDENTIALS not set for vertex provider.")
            yield {"status": "error", "message": "VERTEXAI_CREDENTIALS not set. Point it to your service account JSON file.",
                   "workflow_id": workflow_id}
            return
        if not os.path.exists(creds_path):
            logging.error(f"Orchestrator: Credentials file not found at: {creds_path}")
            yield {"status": "error", "message": "Vertex AI credentials file not found. Check that VERTEXAI_CREDENTIALS in your .env points to a valid service account JSON file.",
                   "workflow_id": workflow_id}
            return
        if not settings.VERTEXAI_PROJECT:
            logging.error("Orchestrator: VERTEXAI_PROJECT not set for vertex provider.")
            yield {"status": "error", "message": "VERTEXAI_PROJECT not set in .env for Vertex AI.",
                   "workflow_id": workflow_id}
            return
        if not settings.VERTEXAI_LOCATION:
            logging.error("Orchestrator: VERTEXAI_LOCATION not set for vertex provider.")
            yield {"status": "error", "message": "VERTEXAI_LOCATION not set in .env for Vertex AI.",
                   "workflow_id": workflow_id}
            return

    # Run CrewAI workflow with real-time progress events.
    # Note: Rate limiting was removed during Phase 2 of codebase cleanup.
    # Direct LLM calls are now used without wrappers. Google Gemini API has
    # sufficient rate limits (1500 RPM) for our use case.
    try:
        yield {"status": "running", "message": f"{EMOJI['ai']} Initializing AI agents...", "progress": 3}

        # Real-time progress events are pushed directly to progress_queue by the
        # CrewAI event bus handlers in progress_events.py during crew.kickoff().
        # The OTel span wraps only run_crew() — the LiteLLM calls inside are
        # auto-captured as child spans by OpenLLMetry. The dryrun gate + repair run
        # AFTER this span closes (R5); their calls are still captured by the
        # authoritative LiteLLM trace callback, just outside this workflow span.
        with create_workflow_span(workflow_id, natural_language_query, model_provider, model_name, settings.ROBOT_LIBRARY,
                                  org_id=org_id, user_id=user_id):
            # run_crew's first element is the assembler crew kickoff's CrewOutput
            # (the terminal task is the Assembler — there is no validator verdict).
            # Unused here; delivered code is read from crew_with_results.tasks[-1]
            # below. Since Task 16, crew_with_results is the ASSEMBLER crew (the
            # pipeline is two single-task kickoffs around the deterministic
            # element stage).
            # org_id comes from the authenticated user (threaded down from the SSE
            # entry point); legacy/unauthenticated callers pass None → unscoped.
            run_result = run_crew(
                natural_language_query, model_provider, model_name, workflow_id=workflow_id,
                progress_queue=progress_queue, org_id=org_id)
            (_crew_output, crew_with_results, optimization_metrics, hint_metadata,
             llm_monitor, crew_stage_metrics, shared_llm,
             crew_guardrail_attempts) = tuple(run_result)[:8]
            # F1: browser-service's change marks, kept beside the steps (never in the
            # assembler's prompt); an eight-member result has none.
            change_waits = getattr(run_result, "change_waits", ()) or ()
            # Elements delivered without a working locator; reported on the complete event.
            not_found = getattr(run_result, "not_found", ()) or ()
            # #166: the fields the plan typed a secret into; they decide how the test types it.
            secret_fields = getattr(run_result, "secret_fields", ()) or ()
            # Task 6: recorded dropdown option locators the assembled test must still hold.
            option_cells = getattr(run_result, "option_cells", ()) or ()
            # Counted elements whose number the page does not hold: a comment in the test, a line for the user.
            page_counts = getattr(run_result, "page_counts", ()) or ()
            # 404, 410 or 5xx from the test's first page: a line for the user, the test stays as it is.
            page_error = getattr(run_result, "page_error", None)
            # Fields in which Enter changed nothing on the page: a line for the user, the test stays as it is.
            idle_enters = getattr(run_result, "idle_enters", ()) or ()
            # Questions of the page (confirm, prompt) the plan does not answer: lines for the user, the test stays as it is.
            dialogs = getattr(run_result, "dialogs", ()) or ()
            # The plan the test was written from; the gate asks one repair for what the test left out.
            plan_steps = getattr(run_result, "plan_steps", ()) or ()
            # The assembler's own call; the gate makes it once more when no repair mends the test.
            write_again = getattr(run_result, "write_again", None)

        # Store hint metadata for the execution phase to consume
        if hint_metadata:
            _store_hint_metadata(workflow_id, hint_metadata)

        # Extract robot code from tasks[-1] (Code Assembler — the terminal task of
        # the assembler crew) and apply the shared normalization pipeline (also used
        # by the dryrun repair path) so both normalize identically.
        robot_code = insert_change_waits(
            extract_and_normalize_robot_code(crew_with_results.tasks[-1].output, secret_fields, plan_steps), change_waits)
        warn_missing_option_locators(robot_code, option_cells)

        # Deterministic robot --dryrun gate + bounded Assembler repair loop + one new writing.
        # Docker down / any error degrades to dryrun_status:'unverified' and still delivers;
        # 'failed' is withheld below, after the metrics. It never raises here. Repair LLM cost is folded into
        # crewai_* below. Runs in this worker thread (blocking Docker I/O is fine —
        # not the asyncio loop) and AFTER create_workflow_span has closed (R5).
        gate = validate_and_repair(
            workflow_id, robot_code, model_provider, model_name,
            progress_queue=progress_queue, change_waits=change_waits, secret_fields=secret_fields,
            option_cells=option_cells, plan_steps=plan_steps, write_again=write_again, user_query=natural_language_query,
        )
        # Last: nothing changes the test after this, so the comment and the user's line say what it checks.
        robot_code, page_counts = note_page_counts(gate["code"], page_counts)
        # Messages the request checks without saying their words, and the test by those the page showed: a line for the user.
        texts = demanded_words(robot_code, words_to_demand(plan_steps))
        # Names only, never a value: a secret the request names that the final test does not type.
        try:
            untyped = [n for n in secret_names_in_query(natural_language_query)
                       if n not in typed_secret_names(robot_code)]
        except Exception:  # a log line only: it never costs the generation
            logging.warning("secret-not-typed check failed (non-blocking)", exc_info=True)
            untyped = []
        if untyped:
            logging.warning("Generated test does not type secret(s) %s as Fill/Type Secret %%NLRF_SECRET_<NAME> "
                            "(signal: secret-not-typed)", ", ".join(untyped))

        logging.info(
            "Generated Robot Framework code is here:\n%s", robot_code)
        logging.info(
            "CrewAI workflow complete. Dryrun gate status: %s", gate["dryrun_status"])

        # ============================================
        # NEW: Collect and merge metrics
        # ============================================
        try:
            # 1. Extract CrewAI metrics
            # Read the shared wrapper's accumulator directly instead of the
            # assembler crew's calculate_usage_metrics(). Both give the same
            # numbers today, but only because the crew is single-agent:
            # calculate_usage_metrics() adds the shared _token_usage once PER
            # AGENT, which triple-counted on the old 3-agent crew. One wrapper
            # per workflow is exact regardless of crew shape, and it prices
            # through the same path as the per-stage figures, so the stages sum
            # to the total. Never raises — returns zeroed usage on failure.
            crewai_metrics = shared_llm.get_workflow_usage()
            logging.info(f"📊 CrewAI metrics: {crewai_metrics}")
            # Fold the dryrun repair crew's LLM cost into the CrewAI bucket. The repair
            # mini-crew replaced the removed validator agent (whose cost used to live
            # here), and it is a FRESH RobotAgents — the main crew's
            # calculate_usage_metrics() never saw these calls, so there is no double
            # count. total_llm_calls/total_cost derive from crewai_metrics below, so the
            # totals update automatically (decision 5 / §5).
            _repair_usage = gate.get("repair_usage") or {}
            if _repair_usage:
                crewai_metrics['llm_calls'] += _repair_usage.get('llm_calls', 0)
                crewai_metrics['cost'] = round(crewai_metrics['cost'] + _repair_usage.get('cost', 0.0), 6)
                crewai_metrics['tokens'] += _repair_usage.get('tokens', 0)
                crewai_metrics['prompt_tokens'] += _repair_usage.get('prompt_tokens', 0)
                crewai_metrics['completion_tokens'] += _repair_usage.get('completion_tokens', 0)
                logging.info(f"📊 Folded dryrun repair usage into CrewAI metrics: {_repair_usage}")

            # 1b. Per-stage breakdown. The planner/assembler entries are drained
            # in-thread at each task boundary (crew_ai/callbacks.py); repair is
            # composed here from the gate's usage plus its own wall time, since
            # the mini-crew has no task callback to drain. Same key set for all
            # three, so a Grafana panel can GROUP BY stage without special cases.
            _stage_metrics = dict(crew_stage_metrics or {})
            # Key off the repair COUNT, not the usage dict. dryrun_service
            # increments dryrun_repairs BEFORE invoking the repair crew and
            # bills repair_duration_s in a `finally`, so a repair that raised —
            # or one whose usage extraction failed and returned {}, which
            # _repair_usage_dict() does by design so cost tracking can never
            # break the gate — still spent real seconds. Keying off the usage
            # dropped the whole stage on that path: the time disappeared from
            # the per-stage panel while remaining inside workflow_duration_s.
            # Zero-fill first, then overlay whatever usage did survive, so the
            # key set matches planner/assembler and the Grafana panel's
            # GROUP BY stage still needs no special case.
            if int(gate.get("dryrun_repairs", 0) or 0) > 0:
                _stage_metrics["repair"] = {
                    "duration_s": gate.get("repair_duration_s", 0.0),
                    "llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                    "tokens": 0, "cost": 0.0,
                    **_repair_usage,
                }

            # Guardrail invocations from BOTH RobotTasks instances: the main
            # crew's (assembly_output) and the repair mini-crew's (repair_output).
            # The names never collide, so a plain merge is unambiguous.
            _guardrail_attempts = dict(crew_guardrail_attempts or {})
            for _name, _count in (gate.get("guardrail_attempts") or {}).items():
                _guardrail_attempts[_name] = _guardrail_attempts.get(_name, 0) + _count

            # 2. Read browser-use metrics from temp file
            temp_storage = get_temp_metrics_storage()
            browser_metrics = temp_storage.read_browser_metrics(workflow_id) or {}
            logging.info(f"📊 Browser-use metrics: {browser_metrics}")
            logging.info(f"📊 DEBUG: browser_metrics tokens = {browser_metrics.get('tokens', 'NOT_FOUND')}")
            logging.info(f"📊 DEBUG: browser_metrics input_tokens = {browser_metrics.get('input_tokens', 'NOT_FOUND')}")
            logging.info(f"📊 DEBUG: browser_metrics output_tokens = {browser_metrics.get('output_tokens', 'NOT_FOUND')}")

            # 3. Create unified metrics
            # Calculate averages
            total_elements = browser_metrics.get('elements_processed', 0)
            browser_llm_calls = browser_metrics.get('llm_calls', 0)
            browser_actual_cost = _browser_use_cost(browser_metrics, model_provider, model_name)

            avg_llm_calls = browser_llm_calls / total_elements if total_elements > 0 else 0
            avg_cost = browser_actual_cost / total_elements if total_elements > 0 else 0

            # browser_llm_calls is len(agent_result.history) — a STEP count, not a
            # call count. They happen to be equal today (all 10 captured runs
            # carrying both numbers agree), but summing a step count into a field
            # named total_llm_calls is a category error, and llm_calls_actual is
            # the measured API-call number the instrumentation cycles added for
            # exactly this. Only the total is corrected: browser_use_llm_calls and
            # the per-element average keep the step-count meaning their CSV series
            # were built on.
            _diag = browser_metrics.get('agent_diagnostics') or {}
            _actual = _diag.get('llm_calls_actual') if isinstance(_diag, dict) else None
            _actual_is_usable = (
                isinstance(_actual, int) and not isinstance(_actual, bool) and _actual > 0
            )
            browser_calls_for_total = _actual if _actual_is_usable else browser_llm_calls

            unified_metrics = WorkflowMetrics(
                workflow_id=workflow_id,
                timestamp=datetime.now(),
                url=extract_url_from_query(natural_language_query),

                # What produced the cost and token figures below. Taken from
                # this call's arguments, not from settings: a caller may pass a
                # provider/model other than the configured default.
                model_provider=model_provider,
                model_name=model_name,

                # Totals
                total_llm_calls=crewai_metrics['llm_calls'] + browser_calls_for_total,
                total_cost=crewai_metrics['cost'] + browser_actual_cost,
                execution_time=browser_metrics.get('execution_time', 0),

                # CrewAI breakdown
                crewai_llm_calls=crewai_metrics['llm_calls'],
                crewai_cost=crewai_metrics['cost'],
                crewai_tokens=crewai_metrics['tokens'],
                crewai_prompt_tokens=crewai_metrics['prompt_tokens'],
                crewai_completion_tokens=crewai_metrics['completion_tokens'],

                # Browser-use breakdown (with granular token tracking)
                browser_use_llm_calls=browser_llm_calls,
                browser_use_cost=browser_actual_cost,
                browser_use_tokens=browser_metrics.get('tokens', 0),
                browser_use_prompt_tokens=browser_metrics.get('input_tokens', 0),
                browser_use_completion_tokens=browser_metrics.get('output_tokens', 0),
                browser_use_cached_tokens=browser_metrics.get('cached_tokens', 0),

                # Browser-use specific
                total_elements=total_elements,
                successful_elements=browser_metrics.get('successful_elements', 0),
                failed_elements=browser_metrics.get('failed_elements', 0),
                success_rate=browser_metrics.get('success_rate', 0.0),
                avg_llm_calls_per_element=avg_llm_calls,
                avg_cost_per_element=avg_cost,
                custom_actions_enabled=browser_metrics.get('custom_actions_enabled', False),
                custom_action_usage_count=browser_metrics.get('custom_action_usage_count', 0),
                session_id=browser_metrics.get('session_id'),

                # Per-element approach metrics for pattern analysis
                element_approach_metrics=browser_metrics.get('element_approach_metrics', []),

                # identify_s phase breakdown (2026-07-26 efficiency check)
                phase_timings=browser_metrics.get('phase_timings'),
                agent_diagnostics=browser_metrics.get('agent_diagnostics'),

                # Workflow wall time — crew kickoffs + element stage + gate.
                workflow_duration_s=round(time.monotonic() - _t0, 3),

                # The deterministic gate's own account of what it did.
                dryrun_status=gate.get("dryrun_status"),
                dryrun_attempts=gate.get("dryrun_attempts"),
                dryrun_repairs=gate.get("dryrun_repairs"),

                crew_stage_metrics=_stage_metrics,
                guardrail_attempts=_guardrail_attempts,
            )

            # 4. Merge optimization metrics from CrewAI run (context reduction, keyword
            # search stats, pattern predictions) — these are tracked inside crew.py
            # but stored in a separate object that was previously dropped here.
            if optimization_metrics is not None:
                if optimization_metrics.context_reduction:
                    unified_metrics.context_reduction = optimization_metrics.context_reduction
                if optimization_metrics.keyword_search_stats:
                    unified_metrics.keyword_search_stats = optimization_metrics.keyword_search_stats
                if optimization_metrics.pattern_learning_stats:
                    unified_metrics.pattern_learning_stats = optimization_metrics.pattern_learning_stats
            elif settings.OPTIMIZATION_ENABLED:
                unified_metrics.optimization_fallback_used = True

            # Populate LLM cleaning stats — each workflow has its own monitor instance
            # so concurrent workflows never share counts. MAIN-crew counters only:
            # the dryrun repair mini-crew (dryrun_service.repair_robot_code) builds a
            # fresh monitor whose cleaning/empty-response counts are deliberately NOT
            # folded here. Its COST is folded into crewai_metrics above; repair is rare
            # and few-call on the SAME model, so the main crew's counts already surface
            # any flakiness. Only cost needs to be exact — these counters do not.
            if llm_monitor is not None:
                unified_metrics.llm_cleaning_stats = llm_monitor.get_numeric_stats()

            collector = get_workflow_metrics_collector()
            # Prefer the org_id threaded into this call. The run row may not be
            # persisted yet on the stream_generate_only / stream_generate_and_run
            # paths, so get_run_owner() can return an all-None row and would persist
            # an authenticated user's metrics as unscoped. Fall back to the
            # registry only when no org_id was threaded through.
            _run_org_id: str | None = org_id
            if _run_org_id is None:
                try:
                    _run_org_id = get_run_registry().get_run_owner(workflow_id).org_id
                except Exception as e:
                    logging.debug("[RUN_REGISTRY] org lookup for metrics failed: %s", e)
            collector.record_workflow(unified_metrics, org_id=_run_org_id)

            _safe_delete_temp_metrics(workflow_id)

            logging.info("✅ Unified metrics recorded successfully")
            logging.info(f"   Total LLM calls: {unified_metrics.total_llm_calls} (CrewAI: {unified_metrics.crewai_llm_calls}, Browser-use: {unified_metrics.browser_use_llm_calls})")
            logging.info(f"   Total cost: ${unified_metrics.total_cost:.4f} (CrewAI: ${unified_metrics.crewai_cost:.4f}, Browser-use: ${unified_metrics.browser_use_cost:.4f})")

        except Exception as metrics_error:
            logging.error(f"❌ Failed to record unified metrics: {metrics_error}", exc_info=True)
            _safe_delete_temp_metrics(workflow_id)

        # Our own broken test is never handed over. Status 'error', as any failed generation: no code, no test
        # version, no run. dryrun_status tells the bench that this one has a metrics row.
        if gate["dryrun_status"] == "failed":
            logging.error("Generated test withheld: run_id=%s still fails the dryrun (signal: test-withheld): %s",
                          workflow_id, redact_secrets(gate.get("dryrun_errors", "")))
            _safe_evict_hint_metadata(workflow_id)
            yield {"status": "error", "message": redact_secrets(gate.get("message") or _NOT_FINISHED_MESSAGE),
                   "workflow_id": workflow_id, "dryrun_status": "failed"}
            return

        # Calculate stats for success message
        lines = len(robot_code.split('\n'))

        # Show finalizing step before completion
        yield {"status": "running", "message": f"{EMOJI['success']} Finalizing test code..."}

        # Confirm the line count; "Success!" is claimed only when every element was found, in the number asked for,
        # the first page answered no error, Enter did something, the test answers every question of the page and holds no
        # words of the page the user should look at
        to_tell = bool(not_found or page_counts or page_error or idle_enters or dialogs or texts)
        if to_tell:
            yield {"status": "running", "message": f"Generated {lines} lines of test code."}
        else:
            yield {"status": "running", "message": f"{EMOJI['success']} Success! Generated {lines} lines of test code."}

        # Terminal 100% — pushed here (the event bus now caps at 80 and crew.py no
        # longer pushes 100) so the bar reaches 100 only AFTER the dryrun gate has
        # finished verifying/repairing (prog-2/prog-6). Guarded for progress_queue=None.
        if progress_queue is not None:
            progress_queue.put({"status": "running", "progress": 100, "message": f"{EMOJI['success']} Test generation complete"})

        # Final completion. Reuse status:'complete' (NO new top-level status — a new
        # value would fall through the frontend switch and hang the button). When the
        # test was not checked, attach dryrun_status so the frontend can say so;
        # why is in the gate's own log line.
        complete_event = {"status": "complete", "robot_code": robot_code, "workflow_id": workflow_id, "message": f"{EMOJI['success']} Test generation complete."}
        if to_tell:
            counts, asked = ([{**entry, "description": redact_secrets(entry["description"])} for entry in entries]
                             for entries in (page_counts, dialogs))
            complete_event["not_found_lines"] = not_found_lines(
                list(not_found), counts, page_error, [redact_secrets(field) for field in idle_enters], asked,
                [{key: redact_secrets(value) for key, value in text.items()} for text in texts])
            complete_event["not_found_notice"] = not_found_notice(
                len(not_found), bool(page_counts), page_error, bool(idle_enters), bool(dialogs), bool(texts))
        if gate["dryrun_status"] != "passed":
            complete_event["dryrun_status"] = gate["dryrun_status"]
        yield complete_event

    except NoSiteNamedError as e:
        logging.info("Request names no website; told the user to add one (#225)")
        _safe_delete_temp_metrics(workflow_id)
        _safe_evict_hint_metadata(workflow_id)
        # The sentence is the whole message: a generic prefix would read as a crash.
        yield {"status": "error", "message": str(e), "workflow_id": workflow_id}
    except (json.JSONDecodeError, AttributeError, ValueError) as e:
        logging.error("Failed to generate valid Robot Framework code: %s", e)
        _safe_delete_temp_metrics(workflow_id)
        _safe_evict_hint_metadata(workflow_id)
        # workflow_id lets the bench detach a failed run — its pre-failure LLM
        # calls are already recorded in llm_traces.
        yield {"status": "error",
               "message": f"Failed to generate valid Robot Framework code: {redact_secrets(str(e))}",
               "workflow_id": workflow_id}
    except Exception as e:
        logging.error(
            f"An unexpected error occurred during the CrewAI workflow: {e}", exc_info=True)

        _safe_delete_temp_metrics(workflow_id)
        _safe_evict_hint_metadata(workflow_id)

        # A setup failure (bad API key, unmounted credentials, billing/API off) is
        # the most likely reason a first run dies here, and litellm reports all of
        # them as a nested google.rpc JSON blob. Translate the ones we recognise
        # into an instruction; anything else keeps the raw text, redacted — the
        # provider quotes the failing request URL, which carries the API key.
        setup_hint = friendly_setup_error(e, model_provider) or friendly_provider_error(e)
        message = setup_hint or f"An error occurred: {redact_secrets(str(e))}"
        yield {"status": "error", "message": message,
               "workflow_id": workflow_id}
    


def run_workflow_in_thread(
    queue: Queue,
    user_query: str,
    model_provider: str,
    model_name: str,
    releaser: "_SlotReleaser | None" = None,
    org_id: str | None = None,
    user_id: str | None = None,
):
    """Runs the synchronous agentic workflow and puts results in a queue.

    Passes the queue to run_agentic_workflow() so it can be forwarded to run_crew(),
    where the CrewAI event bus handlers push real-time progress events directly.

    If a _SlotReleaser is provided, calls releaser.done() unconditionally in the
    finally block so the countdown latch can release the slot even when the
    job was cancelled (server shutdown) and the generator's finally fired
    first.
    """
    try:
        for event in run_agentic_workflow(user_query, model_provider, model_name, progress_queue=queue, org_id=org_id, user_id=user_id):
            queue.put(event)
    except Exception as e:
        logging.error(f"Exception in workflow thread: {e}")
        queue.put({"status": "error", "message": f"Workflow thread failed: {redact_secrets(str(e))}"})
    finally:
        if releaser is not None:
            releaser.done()


# ---------------------------------------------------------------------------
# Private helpers — eliminate duplication across the three stream functions
# ---------------------------------------------------------------------------

class _GenerationError(Exception):
    """Sentinel raised inside _drain_generation_queue to signal the caller should return early.

    Not a real error — caught immediately by the caller's try/except block.
    Using an exception avoids polluting the generator's yield type and keeps
    the caller's control flow explicit.
    """


def _record_run(run_id: str, user: dict | None, user_query: str | None, status: str,
                robot_code: str | None = None, rerun_of: str | None = None,
                error_message: str | None = None, group_id: str | None = None,
                is_platform_admin: bool = False, test_id: str | None = None,
                test_version_id: str | None = None,
                version_reason: str | None = None) -> None:
    """History bookkeeping (test_runs row) — must never break the run pipeline.

    get_run_registry() itself can raise on first use when Postgres is down, so
    the guard sits here rather than relying on the registry's internal
    swallowing alone.

    is_platform_admin becomes test_runs.ran_as_platform_admin (owner
    decision D7), write-once on the row that CREATED it. Every call site
    in this module passes an is_validated_admin result computed once per
    REQUEST rather than once per call — but from two different places.
    _compute_is_platform_admin below serves the generate paths
    (stream_generate_only, stream_generate_and_run, and
    stream_execute_only when nobody handed one in); the two re-run routes
    pass history_scope()'s own flag straight through from
    api/endpoints.py and never reach _compute_is_platform_admin at all.

    test_id/test_version_id/version_reason NAME the test this run belongs to,
    instead of letting the registry derive one (P2 Task 7). Only the
    regeneration and Tests-page-Run paths pass them; RunRegistry._attach_test's
    first branch is the authority on what each combination does.
    """
    try:
        get_run_registry().record_start(
            run_id, user, user_query, status,
            robot_code=robot_code, rerun_of=rerun_of,
            error_message=error_message, group_id=group_id,
            is_platform_admin=is_platform_admin, test_id=test_id,
            test_version_id=test_version_id, version_reason=version_reason,
        )
    except Exception as e:
        logging.error(f"[RUN_REGISTRY] unavailable — run {run_id} not recorded: {e}")


def _read_run_version(run_id: str) -> tuple[str | None, int | None]:
    """The test and version number a run ended up attached to.

    (None, None) on an unattached run, an unknown one, or any failure — the
    caller cannot tell those apart and does not try to: its message says the
    version could not be CONFIRMED, never that it was not saved.
    """
    try:
        return get_run_registry().get_run_version(run_id)
    except Exception as e:
        logging.error(f"[RUN_REGISTRY] version read-back failed for {run_id}: {e}")
        return (None, None)


async def _compute_is_platform_admin(user: dict | None) -> bool:
    """The caller's platform-admin authority, computed ONCE per request.

    is_validated_admin only re-reads the users table when the token's own
    role claim is already "admin" — every other caller returns False before
    that read runs. It still costs a DB round trip for exactly the callers
    who could be flagged, so every entry point below calls this once and
    threads the result to every _record_run call the request makes, rather
    than re-deriving it per write.

    Never raises: a failure here must not break the run pipeline, the same
    rule _record_run itself lives by, so it degrades to False (non-admin)
    exactly as an unresolved caller would — is_validated_admin already fails
    closed internally, but the thread hop is guarded here too, the same
    reasoning _make_start_recorder's own try/except uses around its
    to_thread call.
    """
    try:
        return await asyncio.to_thread(is_validated_admin, user)
    except Exception as e:
        logging.error(
            "[RUN_REGISTRY] platform-admin check failed; treating as non-admin: %s", e)
        return False


_ERROR_MESSAGE_MAX_CHARS = 2000


def _store_failure(result_store: dict, event: dict) -> None:
    """Remember a generation failure so the caller can record a test_runs row.

    The error SSE already carries workflow_id (so the bench can detach failed
    runs); this keeps it, plus the reason, for the history row. Redacted
    BEFORE the cap — the History drawer now shows this stored text verbatim
    (E5b Part B), so a credential a provider quoted back in its own error
    must never reach the row raw.
    """
    result_store["error_message"] = redact_secrets(
        event.get("message") or "Generation failed")[:_ERROR_MESSAGE_MAX_CHARS]
    if event.get("workflow_id"):
        result_store["workflow_id"] = event["workflow_id"]


def _make_start_recorder(user: dict | None, user_query: str | None,
                         is_platform_admin: bool = False,
                         test_id: str | None = None):
    """Return an async callback that opens a test_runs row at status 'running'.

    Without an opening row, a run that dies before either terminal path — the
    process is killed, the container restarts, the machine runs out of memory —
    leaves no trace anywhere, and "never started" is indistinguishable from
    "started and vanished". A row left sitting at 'running' makes that
    difference visible.

    'running' is not a new status: the execute path already writes it. The
    terminal upsert overwrites it, and record_start COALESCEs ownership and
    query, so the later write fills in anything missing here.

    is_platform_admin is the caller's ONE _compute_is_platform_admin result
    for this request — passed straight through to _record_run, not
    recomputed.

    test_id names the test a REGENERATION is regenerating, so the opening row
    attaches to it. Deliberately without a version_reason: this write carries
    no code, so it can only ever attach, never append (spec case 10 / D8 (b)).
    """
    async def _record(workflow_id: str) -> None:
        try:
            run_id = str(uuid.UUID(workflow_id))
        except ValueError:
            logging.warning("[RUN_REGISTRY] non-UUID workflow_id at start; run not opened")
            return
        try:
            await asyncio.to_thread(_record_run, run_id, user, user_query, "running",
                                    is_platform_admin=is_platform_admin,
                                    test_id=test_id)
        except Exception as e:
            # _record_run swallows registry errors itself; this guards the hop
            # into the thread as well. Opening a row is bookkeeping — it must
            # never take down a run that is otherwise fine.
            logging.error("[RUN_REGISTRY] could not open run %s: %s", run_id, e)

    return _record


def _record_generation_failure(result_store: dict, user: dict | None,
                               user_query: str | None,
                               is_platform_admin: bool = False,
                               test_id: str | None = None) -> None:
    """Write a test_runs row for a run that never produced code.

    Without this a generation failure leaves no trace in History: the metrics
    block runs after the dryrun gate, so only a withheld test (broken after its
    new writing) gets a metrics row; any other failure is invisible to Grafana.

    Status 'error' already exists in test_runs and in the SPA's RunStatus and
    filter list, so this adds no vocabulary and needs no UI change.

    is_platform_admin is the caller's ONE _compute_is_platform_admin result
    for this request — passed straight through to _record_run, not
    recomputed.

    test_id attaches a failed REGENERATION to the test it was regenerating
    (owner decision D8 (b), spec case 10): no version is written and
    current_version does not move, but the failure is visible on the test
    rather than lost. A brand-new generation that fails still names no test.
    """
    wf_id = result_store.get("workflow_id")
    if not wf_id:
        # No id means nothing to key the row on; the SSE already told the user.
        return
    try:
        run_id = str(uuid.UUID(wf_id))
    except ValueError:
        logging.warning("[RUN_REGISTRY] non-UUID workflow_id on failure; run not recorded")
        return
    _record_run(run_id, user, user_query, status="error",
                error_message=result_store.get("error_message"),
                is_platform_admin=is_platform_admin, test_id=test_id)


def _set_run_status(run_id: str, status: str, error_message: str | None = None) -> None:
    """Advance a test_runs row's status and record why — never breaks the run pipeline.

    error_message is written EXACTLY (RunRegistry.set_status): None clears a
    stale reason, which is what a passed re-run of a reused run id needs.
    """
    try:
        get_run_registry().set_status(run_id, status, error_message)
    except Exception as e:
        logging.error(f"[RUN_REGISTRY] unavailable — status for {run_id} not recorded: {e}")


def _stored_reason(text: str | None) -> str | None:
    """Failure text as test_runs.error_message holds it: redacted, then capped
    keeping the head. None when there is no text."""
    if not text:
        return None
    return redact_secrets(text)[:_ERROR_MESSAGE_MAX_CHARS] or None


def _failure_reason(
        output_xml_path: str | None, secret_values: list[str] | tuple = ()) -> tuple[str | None, str | None]:
    """(stored reason, plain-English sentence) for a `failed` run — never raises.

    secret_values are masked out of the text BEFORE redaction and the cap, which
    could otherwise split a value or cut it at the limit and leave a fragment.

    Runs inside the try that spans the verdict write and the result event, on
    every failing run (bench included), so an exception here would turn a real
    `failed` into `error` and drop the result event. It returns (None, None)
    instead. The sentence is classified from the SAME stored string, so the
    Generate card and History read one text.
    """
    try:
        text = first_failure_message(output_xml_path)
        message = _stored_reason(mask_values(text, secret_values) if text else text)
        return message, failure_sentence(message)
    except Exception:
        logging.exception(
            "[RUN_REGISTRY] could not derive the failure reason from %s", output_xml_path)
        return None, None


def _run_owner(run_id: str) -> str | None:
    """test_runs owner lookup that never breaks the run pipeline (None on error)."""
    try:
        return get_run_registry().get_owner(run_id)
    except Exception as e:
        logging.error(f"[RUN_REGISTRY] owner lookup failed for {run_id}: {e}")
        return None


# After the 'running' write an execution can legitimately wait for the image
# provision (900 s) and then the execute call (1,860 s by default, from
# TEST_EXECUTION_TIMEOUT) = 2,760 s. A row still 'running' past that plus one
# sweep interval, and never under an hour, was abandoned.
_SWEEP_EVERY_S = 600
_ABANDONED_AFTER_S = max(
    3600,
    runner_exec_client._IMAGE_PROVISION_READ_TIMEOUT_S
    + runner_exec_client._EXECUTE_READ_TIMEOUT_S + _SWEEP_EVERY_S,
)


def _close_abandoned() -> list[str]:
    """Registry lookup and sweep in one call, so a slow construction (Postgres
    down at boot: connect timeout, schema DDL) stays off the event loop."""
    return get_run_registry().close_abandoned_runs(_ABANDONED_AFTER_S)


async def sweep_abandoned_runs_forever() -> None:
    """Close 'running' rows a dead server left behind, every _SWEEP_EVERY_S.

    Sweeps first, then sleeps. A failed sweep is logged and the loop
    carries on; cancelling the task is the only way it ends."""
    logging.info(
        "[RUN_REGISTRY] abandoned-run sweeper started (limit %ss, every %ss)",
        _ABANDONED_AFTER_S, _SWEEP_EVERY_S)
    while True:
        try:
            closed = await asyncio.to_thread(_close_abandoned)
            if closed:
                logging.warning(
                    "[RUN_REGISTRY] closed %s abandoned run(s) still 'running' "
                    "after %ss: %s", len(closed), _ABANDONED_AFTER_S,
                    ", ".join(closed))
        except Exception as e:
            logging.error(f"[RUN_REGISTRY] abandoned-run sweep failed: {e}")
        await asyncio.sleep(_SWEEP_EVERY_S)


# Jobs that outlive their HTTP response. A strong reference per task: the event
# loop holds tasks weakly, so an unreferenced one can be collected mid-run.
_detached_jobs: set[asyncio.Task] = set()
_JOB_DONE = object()
# A quiet relay sends an SSE comment this often. A proxy in front of the API
# cuts a stream that sends nothing (AWS ALB 60 s, Cloudflare 100 s idle), and a
# test run is silent for as long as it runs. Every client skips non-data lines.
_RELAY_HEARTBEAT_S = 15


async def _pump_job(job, events: asyncio.Queue, reader_gone: asyncio.Event, name: str) -> None:
    """Drive one detached job to its end, handing its events to the relay while a reader is there."""
    try:
        async for sse in job:
            if not reader_gone.is_set():
                events.put_nowait(sse)
    except Exception as e:
        # Logged here, always: a reader that leaves between this put
        # and its own next read would otherwise take the error with it.
        logging.exception("[DETACHED] stream job failed: %s", name)
        if not reader_gone.is_set():
            events.put_nowait(e)
    finally:
        events.put_nowait(_JOB_DONE)


def _detached(job_fn):
    """Run a stream's job to its end whether or not anyone is still reading it.

    Every terminal write of a run — its status and reason, the learning
    record, artifact persistence — lives inside the stream's own body. Served
    directly, that body is cancelled the moment the client leaves (Starlette
    cancels the response; measured: CancelledError at the parked await), while
    the workflow thread and the Docker run finish with nobody left to record
    the outcome: the row reads 'running' forever.

    So the job runs in its own task and the response only relays what it
    emits. A reader that leaves stops the relay, never the job. The job's own
    finally blocks still release the slot — now when the work has ended, not
    when the reader went away.

    What this does not cover: the process dying mid-run. Nothing is left
    alive to write anything then.
    """
    @functools.wraps(job_fn)
    async def stream(*args, **kwargs):
        events: asyncio.Queue = asyncio.Queue()
        reader_gone = asyncio.Event()
        task = asyncio.create_task(
            _pump_job(job_fn(*args, **kwargs), events, reader_gone, job_fn.__name__))
        _detached_jobs.add(task)
        task.add_done_callback(_detached_jobs.discard)
        try:
            while True:
                try:
                    # A timed-out get() leaves the queue untouched: an item is
                    # only taken when get() returns.
                    item = await asyncio.wait_for(events.get(), _RELAY_HEARTBEAT_S)
                except TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                if item is _JOB_DONE:
                    break
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            reader_gone.set()

    return stream


def _capacity_error_sse(stage: str) -> str:
    """Return a formatted SSE capacity-exceeded error string for the given pipeline stage."""
    max_wf = settings.MAX_CONCURRENT_WORKFLOWS
    return (
        f"data: {json.dumps({'stage': stage, 'status': 'error', 'message': f'Service is at capacity ({max_wf}/{max_wf} active workflows). Please try again later.'})}\n\n"
    )


def _start_workflow_thread(
    q: Queue, user_query: str, model_provider: str, model_name: str, releaser: "_SlotReleaser",
    org_id: str | None = None,
    user_id: str | None = None,
) -> Thread:
    """Start the workflow thread, pre-decrementing the releaser if start() raises.

    If Thread.start() fails before the thread ever runs, the thread's share of the
    latch will never be decremented by run_workflow_in_thread's finally block.
    Pre-decrementing here ensures the generator's own done() still reaches zero.
    """
    thread = Thread(
        target=run_workflow_in_thread,
        args=(q, user_query, model_provider, model_name, releaser),
        kwargs={"org_id": org_id, "user_id": user_id},
    )
    try:
        thread.start()
    except Exception:
        releaser.done()
        raise
    return thread


async def _drain_generation_queue(workflow_thread: Thread, q: Queue, result_store: dict,
                                  on_workflow_id=None):
    """Drain the workflow queue, yielding SSE generation events.

    Populates result_store with 'robot_code' and 'workflow_id' on completion.
    Raises _GenerationError when an error event is seen or no code is produced,
    so the caller can return early.  The error SSE is always yielded before
    raising, so the client receives it.

    on_workflow_id, when given, is awaited ONCE with the workflow_id the first
    time any event carries it — which is the opening 'running' event, long
    before either terminal path. That is what lets the caller open a history row
    for a run that may never reach a terminal event at all.
    """
    async def _note_workflow_id(event: dict) -> None:
        """Fire on_workflow_id once, on the first event that carries an id.

        Called from BOTH drain loops: a short run can finish before the
        is_alive() loop runs at all, leaving every event to the buffered drain
        below — which is exactly the vanished-run case this exists to catch.
        """
        if on_workflow_id is None or not event.get("workflow_id"):
            return
        already_seen = result_store.get("workflow_id") is not None
        result_store["workflow_id"] = event["workflow_id"]
        if not already_seen:
            await on_workflow_id(event["workflow_id"])

    while workflow_thread.is_alive():
        try:
            event = q.get_nowait()
            # The opening row is still written before the event is yielded.
            # The job no longer dies at a yield when the client leaves (it
            # runs detached), but the row must exist before any terminal
            # write can happen, so it is noted first.
            await _note_workflow_id(event)
            yield f"data: {json.dumps({'stage': 'generation', **event})}\n\n"
            if event.get("status") == "complete" and "robot_code" in event:
                result_store["robot_code"] = event["robot_code"]
                result_store["workflow_id"] = event.get("workflow_id")
                workflow_thread.join()
                return
            elif event.get("status") == "error":
                _store_failure(result_store, event)
                workflow_thread.join()
                raise _GenerationError()
        except Empty:
            yield ": heartbeat\n\n"
            await asyncio.sleep(1)

    # Thread finished — drain any remaining buffered events
    while not q.empty():
        event = q.get_nowait()
        await _note_workflow_id(event)  # before the yield — see the loop above
        yield f"data: {json.dumps({'stage': 'generation', **event})}\n\n"
        if event.get("status") == "complete" and "robot_code" in event:
            result_store["robot_code"] = event["robot_code"]
            result_store["workflow_id"] = event.get("workflow_id")
        elif event.get("status") == "error":
            _store_failure(result_store, event)
            raise _GenerationError()

    if not result_store.get("robot_code"):
        msg = "Agentic workflow finished without generating code."
        logging.error(msg)
        _store_failure(result_store, {"message": msg})
        yield f"data: {json.dumps({'stage': 'generation', 'status': 'error', 'message': msg})}\n\n"
        raise _GenerationError()


async def _stream_docker_execution(
        run_id: str, robot_code: str, user_query: str | None, release_slot,
        user_id: str | None = None):
    """Save robot_code to disk, run in Docker, and trigger learning.

    A test that names org secrets (%NLRF_SECRET_X) gets them as container env,
    looked up for user_id's org; one whose secret is missing or unreadable is
    refused before Docker. Every runner-derived text on this path is masked.

    Yields SSE data strings for all execution events (build progress, result, errors).
    Handles all error paths internally — the caller's finally block remains
    responsible for slot and hint-cache cleanup.

    release_slot is a 0-arg callable (the caller's _SlotReleaser.done). It is
    invoked the moment the result SSE has been sent, so the concurrency slot is
    freed before the background learning steps — the second of which may make a
    5-30s attribution LLM call. Idempotent: the caller's finally releases the
    slot too.

    Learning runs in two halves around artifact persistence: the record half
    immediately after the result SSE (so a feedback POST finds the row), the
    attribution half after persist_run (so its LLM call cannot delay a durable
    report).
    """
    test_filename = "test.robot"
    test_filepath = str(get_artifact_store().run_dir(run_id, create=True) / test_filename)

    def _write_test_file():
        # Run clicks reuse the run id: a link the last run left here would be written through.
        if is_planted(test_filepath):
            os.unlink(test_filepath)
        with open(test_filepath, "w", encoding="utf-8") as f:
            f.write(robot_code)

    try:
        await asyncio.to_thread(_write_test_file)
        logging.info(f"📝 Saved test code to {test_filepath}")
    except Exception as e:
        logging.error(f"Failed to save test code: {e}")
        _safe_evict_hint_metadata(run_id)
        # Built once, before the write, so the row and the event say the same.
        save_error = f"Failed to save test code: {redact_secrets(str(e))}"[
            :_ERROR_MESSAGE_MAX_CHARS]
        await asyncio.to_thread(_set_run_status, run_id, "error", save_error)
        # run_id here for the same reason it is on the first event below:
        # this is the only execution event that can arrive BEFORE it, so a
        # client that never sees another one still learns which run failed.
        yield f"data: {json.dumps({'stage': 'execution', 'status': 'error', 'run_id': run_id, 'message': save_error})}\n\n"
        return

    # Org secrets the test names. No names: today's path, no lookup, no masking.
    # The refusal texts hold names and exception TYPES only, never a value.
    secrets_by_name: dict[str, str] = {}
    secret_names = secret_names_in_code(robot_code)
    if secret_names:
        refusal = None
        try:
            org_id = await asyncio.to_thread(org_of, user_id)
            if org_id:
                secrets_by_name = await asyncio.to_thread(get_values, org_id, secret_names)
        except SecretsUnavailable as e:
            refusal = str(e)
        except InvalidToken:
            refusal = ("This test's secrets cannot be read with this server's SECRETS_ENCRYPTION_KEY. "
                       "Add them again on the Secrets page, then run it again.")
        except Exception as e:
            logging.error("Could not read the secrets of run %s (%s)", run_id, type(e).__name__)
            refusal = f"Could not read this test's secrets ({type(e).__name__})."
        else:
            missing = [n for n in secret_names if n not in secrets_by_name]
            if missing:
                refusal = (f"This test needs the secret(s) {', '.join(missing)}, which your "
                           "organization does not hold. Add them on the Secrets page, then run it again.")
        if refusal:
            _safe_evict_hint_metadata(run_id)
            await asyncio.to_thread(_set_run_status, run_id, "error", refusal)
            yield f"data: {json.dumps({'stage': 'execution', 'status': 'error', 'run_id': run_id, 'message': refusal})}\n\n"
            return
    secret_values = list(secrets_by_name.values())

    try:
        # Phase 4: execution goes through the socket-holding executor; FastAPI
        # no longer touches Docker. ensure_image is required — if it raises
        # (executor unreachable / image build failed) the except below converts
        # it to an execution-error event, since there is no image to run on.
        # Announce BEFORE ensure_image, not after. On a first run this call pulls
        # the runner image and returns only when it is on disk — measured 98.8s on
        # a cold machine — and yielding afterwards left the client silent for that
        # entire wait, which reads as a hang. This also moves the execution stage's
        # first event ahead of image provisioning, so exec_s now covers it; on a
        # warm machine ensure_image is a local image lookup, so the difference is
        # sub-second and the bench is unaffected.
        #
        # run_id rides on this event because it is the FIRST one execution
        # can yield, and /execute-test is an SSE stream with no response body
        # for the id to come back in — so without it the SPA cannot learn
        # which run it just started and reloads the whole list to guess
        # (owner ruling R7-5). A key on an existing event rather than a new
        # event: both SPA clients read fields by name off each event and
        # ignore ones they do not know, and no test asserts an exact
        # execution-event dict.
        yield f"data: {json.dumps({'stage': 'execution', 'status': 'running', 'run_id': run_id, 'message': 'Preparing execution environment (on the first run this downloads the test runner image, which can take a few minutes)...'})}\n\n"
        await asyncio.to_thread(runner_exec_client.ensure_image)

        logging.info(f"🚀 Executing test: {test_filename}")
        if secrets_by_name:
            result = await asyncio.to_thread(
                runner_exec_client.execute, run_id, test_filename,
                env={f"NLRF_SECRET_{n}": v for n, v in secrets_by_name.items()})
        else:
            result = await asyncio.to_thread(runner_exec_client.execute, run_id, test_filename)
        if secret_values:
            # The runner's folder is scrubbed already; this is the second lock.
            if isinstance(result.get("message"), str):
                result["message"] = mask_values(result["message"], secret_values)
            if isinstance(result.get("result"), dict) and isinstance(result["result"].get("logs"), str):
                result["result"]["logs"] = mask_values(result["result"]["logs"], secret_values)

        # History row: only passed/failed are real verdicts (from output.xml);
        # anything else means the run errored before producing one.
        _status = result.get("test_status")
        _verdict = _status if _status in ("passed", "failed") else "error"
        # Why, with the verdict. `result` carries only a generic message, so a
        # failed run's reason is read from output.xml — off the event loop, and
        # through _failure_reason, which cannot raise. A passed run stores
        # None, clearing a reason left by an earlier run of the same id.
        if _verdict == "failed":
            _reason, result["failure_sentence"] = await asyncio.to_thread(
                _failure_reason, result.get("output_xml_path"), secret_values)
        elif _verdict == "error":
            _reason = _stored_reason(str(result.get("message") or ""))
            # The row gets the capped, redacted text (Ruling R6); the SSE
            # event below streams `result` as-is, so without this the raw
            # message — a malformed or version-skewed runner body — reaches
            # the browser unredacted. Redact only, don't cap: the other
            # execution-error site in this function deliberately streams the
            # full redacted text and stores the capped copy.
            if result.get("message"):
                result["message"] = redact_secrets(str(result["message"]))
        else:
            _reason = None
        await asyncio.to_thread(_set_run_status, run_id, _verdict, _reason)

        yield f"data: {json.dumps({'stage': 'execution', **result})}\n\n"

        # The user now has their result. Release the workflow slot before the
        # background learning step so a Case B re-run's Trigger 1 LLM call
        # (~5-30s) does not hold concurrency capacity it has no need for.
        release_slot()

        # Learning, half 1 of 2: submit this run's execution record NOW, before
        # the artifact work below. In practice the SPA cannot race this: the
        # generator holds the stream open through _process_learning_attribution
        # and GeneratePage.tsx gates the feedback panel on !busy, so the
        # measured gap between the result SSE and Submit being clickable is
        # 606ms and 478ms on two real runs, not milliseconds. The reorder is
        # still worth having for API callers that poll rather than gate on the
        # stream — every step this write sits behind is a step it can lose a
        # race by, for those callers.
        # The two change-wait lines, the three row-click guard lines (#222), the value waits and the moves to another tab are
        # the framework's, not the assembler's: learning must not score them or show them back to the LLM. The test that ran
        # keeps them.
        learning_code = remove_tab_switches(remove_row_click_guard(remove_change_waits(robot_code)))
        learning_ctx = await asyncio.to_thread(
            _process_learning_record, run_id, user_query, learning_code, result)

        # Inline screenshots BEFORE persist_run so the durable copy (local serve
        # or S3 upload) is self-contained for the CSP-sandboxed report route.
        # Wrapped: an inlining failure must never fail a successful run.
        try:
            n = await asyncio.to_thread(
                inline_report_screenshots, get_artifact_store().run_dir(run_id))
            logging.info("Inlined %d report screenshot reference(s) for %s", n, run_id)
        except Exception as e:
            logging.warning("Report screenshot inlining failed for %s: %s", run_id, e)

        # Artifacts are final — make them durable (no-op locally; S3 upload
        # otherwise). persist_run never raises, so a failed upload cannot turn
        # a successful run into an error.
        await asyncio.to_thread(get_artifact_store().persist_run, run_id)

        # Learning, half 2 of 2: hint attribution makes a 5-30s LLM call, so it
        # stays behind artifact durability. None means the record half stored
        # nothing (learning off, empty query, or it threw) — there is nothing to
        # credit against.
        if learning_ctx is not None:
            await asyncio.to_thread(
                _process_learning_attribution, run_id, user_query, learning_code,
                result, *learning_ctx)

    except Exception as e:
        logging.error(f"An error occurred during Docker execution: {mask_values(str(e), secret_values)}")
        _safe_evict_hint_metadata(run_id)
        # Unlike its siblings above, this message has no prefix — so an exception
        # that stringifies to '' (a no-arg TimeoutError, a bare DockerException)
        # would leave the client with status='error' and nothing to show, and the
        # log line above as the only record of the cause. Name the type instead.
        # Built before the write: the row stores it capped (a runner system
        # error carries up to 400 lines of container stderr), the event keeps
        # it whole.
        detail = redact_secrets(mask_values(str(e), secret_values)) or type(e).__name__
        await asyncio.to_thread(
            _set_run_status, run_id, "error", detail[:_ERROR_MESSAGE_MAX_CHARS])
        # Persist whatever artifacts the run produced before erroring (a partial
        # log.html is still useful). Best-effort: persist_run never raises and
        # no-ops when there is no staging dir. Without this, an errored run's
        # report is served only from the originating replica's local staging and
        # 404s on any other replica in an S3 deployment.
        await asyncio.to_thread(get_artifact_store().persist_run, run_id)
        yield f"data: {json.dumps({'stage': 'execution', 'status': 'error', 'message': detail})}\n\n"


async def _confirm_version(
    run_id: str | None, user: dict | None, user_query: str | None,
    robot_code: str | None, is_platform_admin: bool,
    test_id: str | None, version_reason: str | None,
) -> str:
    """The regeneration stream's terminal event, built from a READ-BACK.

    Generation's own 'complete' event says the LLM produced code, which is a
    different fact from "version n+1 exists". record_start swallows every
    failure — a lost connection, a lock timeout, and in particular a deadlock
    with either folder-move route, because no lock order avoids both
    (measured) — so the only honest way to report success is to go and look.

    Exactly ONE retry when nothing is found, and it is safe to repeat: the
    registry's named-test branch never appends to a run whose row already
    names a version, so a retry after a write that actually succeeded is a
    no-op. It is a NEW _record_run call site, so it passes is_platform_admin
    like the other five — the retry can be the write that CREATES the row
    when the first was lost outright, and that column is write-once on
    whichever write does.

    When the second read-back still finds nothing, the event says the version
    could not be CONFIRMED. This function cannot tell "it was not saved" from
    "I could not check" — a read failure answers (None, None) exactly like a
    missing row — and telling someone their work was lost when it may be in
    the database is the one wrong answer available here.
    """
    attached = n = None
    if run_id:
        attached, n = await asyncio.to_thread(_read_run_version, run_id)
        if n is None:
            await asyncio.to_thread(
                _record_run, run_id, user, user_query, status="generated",
                robot_code=robot_code, is_platform_admin=is_platform_admin,
                test_id=test_id, version_reason=version_reason)
            attached, n = await asyncio.to_thread(_read_run_version, run_id)
    if attached is None or n is None:
        return f"data: {json.dumps({'stage': 'version', 'status': 'error', 'run_id': run_id, 'message': 'Generation finished, but the new version could not be confirmed. Reload the test list to see whether it is there.'})}\n\n"
    return f"data: {json.dumps({'stage': 'version', 'status': 'complete', 'test_id': attached, 'n': n, 'run_id': run_id})}\n\n"


@_detached
async def stream_generate_only(
    user_query: str, model_provider: str, model_name: str, user: dict | None = None,
    regenerate_test_id: str | None = None, version_reason: str | None = None,
    report_version: bool = False,
) -> AsyncGenerator[str, None]:
    """
    Generates Robot Framework test code without executing it.
    Allows user to review and edit before execution.

    user: the authenticated requester (from require_user) — recorded on the
    test_runs history row so regular users can see their own runs.

    regenerate_test_id/version_reason/report_version are POST
    /api/tests/{test_id}/versions' three parameters, and POST /generate-test
    passes none of them, so its behaviour is unchanged.

    regenerate_test_id reaches ALL THREE writes this function makes — the
    opening row, the failure row and the success row — because a
    regeneration that dies must still be visible on the test it was
    regenerating (spec case 10), and one that succeeds must append to that
    test rather than mint a second one. version_reason rides on the SUCCESS
    write alone; it is the label spec section 7.4 records and the route
    computes it when the request arrives, never here.

    report_version ends the stream with a `stage: "version"` event built from
    a READ-BACK of what actually landed, because record_start swallows every
    failure it meets — a deadlock with either folder-move route included, and
    no lock order avoids both (measured). It is set for `mode: "new_test"`
    too, where regenerate_test_id is None and the read-back names the test
    that was MINTED.
    """
    if not _acquire_workflow_slot():
        yield _capacity_error_sse("generation")
        return

    # Two-party latch: thread + generator both call done().
    # Slot is released only when the last of the two finishes.
    # This prevents premature release when the job is cancelled (server
    # shutdown) while the LLM thread is still running.
    releaser = _SlotReleaser()
    try:
        # Computed ONCE for this request — see _compute_is_platform_admin.
        is_platform_admin = await _compute_is_platform_admin(user)
        q = Queue()
        org_id = user.get("org_id") if user else None
        user_id = user.get("user_id") if user else None
        workflow_thread = _start_workflow_thread(q, user_query, model_provider, model_name, releaser, org_id=org_id, user_id=user_id)
        result_store: dict = {}
        try:
            async for sse in _drain_generation_queue(
                    workflow_thread, q, result_store,
                    on_workflow_id=_make_start_recorder(
                        user, user_query, is_platform_admin,
                        test_id=regenerate_test_id)):
                yield sse
        except _GenerationError:
            await asyncio.to_thread(
                _record_generation_failure, result_store, user, user_query,
                is_platform_admin, regenerate_test_id)
            # No version event here, deliberately: nothing was generated, so
            # there is nothing to confirm and generation's own error event is
            # the client's last word (spec case 10 / 37 (b)).
            return

        # History row: a generate-only run is terminal at 'generated' until the
        # user executes it (execute-test upserts the same id to 'running').
        wf_id = result_store.get("workflow_id")
        run_id = None
        if wf_id:
            try:
                run_id = str(uuid.UUID(wf_id))
            except ValueError:
                logging.warning("[RUN_REGISTRY] non-UUID workflow_id from generation; run not recorded")
        if run_id:
            await asyncio.to_thread(
                _record_run, run_id, user, user_query, status="generated",
                robot_code=result_store.get("robot_code"),
                is_platform_admin=is_platform_admin,
                test_id=regenerate_test_id, version_reason=version_reason)

        logging.info("✅ Test generation complete. Ready for user review.")
        if report_version:
            yield await _confirm_version(
                run_id, user, user_query, result_store.get("robot_code"),
                is_platform_admin, regenerate_test_id, version_reason)
    finally:
        releaser.done()  # Generator's share of the latch


@_detached
async def stream_execute_only(
    robot_code: str, user_query: str = None, workflow_id: str = None, user: dict | None = None,
    history_query: str | None = None, rerun_of: str | None = None,
    group_id: str | None = None, is_platform_admin: bool | None = None,
    test_id: str | None = None, test_version_id: str | None = None,
) -> AsyncGenerator[str, None]:
    """
    Executes provided Robot Framework test code in Docker container.
    Accepts user-edited or manually-written code.

    Args:
        robot_code: Robot Framework test code to execute
        user_query: Optional original user query for pattern learning
        workflow_id: Optional workflow ID from generation phase (for unified ID tracking)
        user: Authenticated requester (require_user) for the test_runs history row
        history_query: Description for the test_runs history row ONLY — used by
            history reruns, which re-execute stored code verbatim. Deliberately
            NOT passed to learning: a rerun has no generation step, so a pass
            would double-count the original (query -> code) evidence and a fail
            usually means site drift, not bad generation.
        rerun_of: The ORIGINAL run this re-run was cloned from (root-flattened
            by the endpoint). Stored on the history row so /api/feedback can
            route feedback to the run that owns the learning record.
        group_id: The folder of the run this one was cloned from — a re-run
            stays where its source was filed until the user moves it. Set only
            by the rerun path. record_start re-checks it against the CALLER'S
            org — the token's, or the one _lookup_org_id derives — and drops
            it if the folder is not that org's, so a folder a platform admin
            could see but the caller's org could not never reaches the row.
            That is not always the org the row ends up carrying: the check
            runs before _attach_test, which can replace it with the TEST'S
            org (D6). See _fileable_group_id and delete_group in
            core/run_registry.py for the gap that leaves. Org only — there is
            no owner term in that check, and there should not be: D5 lets any
            org member re-run a published test, and their re-run stays in the
            folder.
        is_platform_admin: Pre-computed platform-admin flag. Both
            re-run routes in api/endpoints.py — _rerun_from_history
            (History's "Run again") and _run_current_version (the Tests
            page's Run) — already hold this from their own
            history_scope() call and pass it here instead of paying for
            a second one. Only the third caller, execute_test_only's
            paste-and-execute path, leaves it None and pays for the
            computation below.
        test_id/test_version_id: The test and the exact version being run,
            set only by POST /execute-test's test_id path (the Tests page's
            Run). The version is named rather than derived so a run that
            starts just before a regeneration lands keeps the version it
            actually executed (spec case 14), and the registry checks the
            PAIR before storing it. No group_id goes with them: a NULL folder
            column on the run can never go stale, and the run inherits its
            test's folder by join.
    """
    if not robot_code or not robot_code.strip():
        yield f"data: {json.dumps({'stage': 'execution', 'status': 'error', 'message': 'No test code provided'})}\n\n"
        return

    if not _acquire_workflow_slot():
        yield _capacity_error_sse("execution")
        return

    # Single-participant latch (no separate generation thread). The slot is
    # released early by _stream_docker_execution the moment the result SSE is
    # sent; this releaser's finally call is the guaranteed fallback for paths
    # that never reach that point. done() is idempotent — calling it twice
    # releases the slot exactly once.
    releaser = _SlotReleaser(participant_count=1)

    # Guard: finally must not raise NameError if we return before run_id is assigned
    # (happens when workflow_id is present but fails UUID validation).
    run_id = None
    claimed = False
    try:
        # Computed ONCE for this request — see _compute_is_platform_admin.
        # Both re-run routes already have it from history_scope and pass
        # it in above; only execute_test_only's paste-and-execute path
        # leaves this None and pays for the computation here instead.
        if is_platform_admin is None:
            is_platform_admin = await _compute_is_platform_admin(user)

        # Validate or generate the run ID.
        # workflow_id comes from an untrusted request body; if present it must be a
        # canonical UUID4 string so it is safe to use as a directory name.
        # Path traversal (e.g. "../../tmp/x") is blocked because uuid.UUID() rejects
        # anything that is not a 32-hex-digit UUID representation.
        if workflow_id:
            try:
                run_id = str(uuid.UUID(workflow_id))  # normalises and validates format
            except ValueError:
                yield f"data: {json.dumps({'stage': 'execution', 'status': 'error', 'message': 'Invalid workflow_id: must be a UUID'})}\n\n"
                return
            # A client-supplied id can reference another user's run. Never let
            # one user overwrite another's artifacts (robot_tests/{id}) or
            # history row: reuse is allowed only when the row is unowned/
            # unknown or owned by this requester — otherwise fork to a fresh id.
            owner = await asyncio.to_thread(_run_owner, run_id)
            if owner is not None and user is not None and owner != user.get("user_id"):
                logging.warning(
                    f"[RUN_REGISTRY] run {run_id} is owned by another user — forking to a fresh run id"
                )
                run_id = str(uuid.uuid4())
        else:
            run_id = str(uuid.uuid4())
        logging.info(f"🆔 Execution ID (unified): {run_id}")

        # One execution per run id at a time (see _executing_run_ids).
        claimed = _try_claim_run_id(run_id)
        if not claimed:
            yield f"data: {json.dumps({'stage': 'execution', 'status': 'error', 'run_id': run_id, 'message': 'This run is still in progress on the server. Its result will appear in History when it finishes.'})}\n\n"
            return

        # History row. When this run_id came from a generation by another (or
        # the same) session, the upsert only advances status — the original
        # owner/query attribution is write-once.
        await asyncio.to_thread(
            _record_run, run_id, user, history_query or user_query, status="running",
            robot_code=robot_code, rerun_of=rerun_of, group_id=group_id,
            is_platform_admin=is_platform_admin, test_id=test_id,
            test_version_id=test_version_id)

        async for sse in _stream_docker_execution(
                run_id, robot_code, user_query, releaser.done,
                user_id=user["user_id"] if user else None):
            yield sse
    finally:
        # Guard against CancelledError (BaseException, not caught by except above):
        # if the task was cancelled between await points, _process_learning_record never
        # ran and its cache pop never fired. No-op if already consumed.
        # Only the request that claimed the id cleans up: a refused one must not
        # evict hint metadata, or release the claim, of the run still executing.
        if claimed:
            _safe_evict_hint_metadata(run_id)
            _release_run_id(run_id)
        releaser.done()


@_detached
async def stream_generate_and_run(
    user_query: str, model_provider: str, model_name: str, user: dict | None = None
) -> AsyncGenerator[str, None]:
    """
    Legacy endpoint: Generates and executes test in one flow.
    Kept for backward compatibility.
    """
    if not _acquire_workflow_slot():
        yield _capacity_error_sse("generation")
        return

    # Two-party latch: thread (phase 1 — LLM generation) + generator (phase 2 — Docker).
    # Slot is released only when both have finished, preventing premature release
    # when the job is cancelled (server shutdown) during phase 1 while the LLM
    # thread is still consuming quota.
    releaser = _SlotReleaser()
    # Guard: finally must not raise NameError if we return before run_id is assigned
    # (happens when UUID validation fails or generation errors before reaching execution).
    run_id = None
    try:
        # Computed ONCE for this request — see _compute_is_platform_admin.
        is_platform_admin = await _compute_is_platform_admin(user)
        q = Queue()
        org_id = user.get("org_id") if user else None
        user_id = user.get("user_id") if user else None
        workflow_thread = _start_workflow_thread(q, user_query, model_provider, model_name, releaser, org_id=org_id, user_id=user_id)

        result_store: dict = {}
        try:
            async for sse in _drain_generation_queue(
                    workflow_thread, q, result_store,
                    on_workflow_id=_make_start_recorder(user, user_query, is_platform_admin)):
                yield sse
        except _GenerationError:
            await asyncio.to_thread(
                _record_generation_failure, result_store, user, user_query, is_platform_admin)
            return

        robot_code = result_store["robot_code"]
        workflow_id = result_store.get("workflow_id")

        # Validate workflow_id before using as a directory name: uuid.UUID() rejects
        # anything that is not a canonical UUID, blocking path traversal like "../../tmp/x".
        if workflow_id:
            try:
                run_id = str(uuid.UUID(workflow_id))
            except ValueError:
                yield f"data: {json.dumps({'stage': 'execution', 'status': 'error', 'message': 'Invalid workflow_id'})}\n\n"
                return
        else:
            run_id = str(uuid.uuid4())
        logging.info(f"🆔 Execution ID (unified with generation): {run_id}")

        # History row: generation is done and Docker execution starts now.
        await asyncio.to_thread(
            _record_run, run_id, user, user_query, status="running", robot_code=robot_code,
            is_platform_admin=is_platform_admin)

        async for sse in _stream_docker_execution(
                run_id, robot_code, user_query, releaser.done,
                user_id=user["user_id"] if user else None):
            yield sse
    finally:
        # Guard against CancelledError (BaseException, not caught by except above):
        # if the task was cancelled between await points, _process_learning_record never
        # ran and its cache pop never fired. No-op if already consumed.
        if run_id is not None:
            _safe_evict_hint_metadata(run_id)
        releaser.done()  # Generator's share of the latch
