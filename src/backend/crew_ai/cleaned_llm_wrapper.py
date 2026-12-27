"""
LLM Wrapper - LLM instantiation with output cleaning for CrewAI agents.

This module provides a single CleanedLLMWrapper that works for all providers:
- Gemini  models (Google AI Studio): model="gemini/gemini-2.5-flash"   (prefix added by get_llm())
- Vertex  models (Google Cloud):     model="vertex_ai/gemini-2.5-flash" (prefix added by get_llm())
- Local   models (Ollama):           model="ollama/<model_name>"         (prefix added by get_llm())
- OpenRouter models:                 model="openrouter/<org>/<model>"    (prefix added by get_llm())

Callers always pass bare model names (e.g. "gemini-2.5-flash") via ONLINE_MODEL.
get_llm() derives the LiteLLM-routable string based on MODEL_PROVIDER.

The wrapper intercepts every LLM call via call() to apply Action/ActionInput
cleaning and rate-limit retry logic, then delegates to LiteLLM for the actual
API call.

LiteLLM Callback for per-call traces:
    _litellm_trace_callback() is registered once in litellm.success_callback.
    It fires after every successful LiteLLM completion, capturing per-call
    tokens and cost (computed by LiteLLM's pricing tables) and writing a row
    to data/llm_traces.db via get_trace_store(). This bypasses the broken
    opentelemetry-instrumentation-vertexai which creates empty-attribute spans.
    The callback is thread-safe: get_trace_store() uses WAL + threading.Lock.
    OTel context (trace_id, span_id, workflow_id) is read from the calling
    thread's OTel context, so each concurrent workflow's callbacks are isolated.

WHY CleanedLLMWrapper OVERRIDES __new__:
    LLM.__new__ is a factory method that, for known providers (gemini, openai,
    anthropic, azure, bedrock), unconditionally calls _get_native_provider()
    BEFORE checking is_litellm. _get_native_provider() does a live import of
    the provider SDK (e.g. google-genai for Gemini). If the SDK is not
    installed, this raises ImportError immediately — is_litellm is never
    checked. By overriding __new__ in CleanedLLMWrapper, LLM.__new__ is never
    called at all: we create the instance via object.__new__ and initialize via
    BaseLLM.__init__ directly, identical to LLM.__new__'s own LiteLLM fallback
    path (llm.py lines 404-406). No provider SDK is imported; LiteLLM handles
    all API communication.

NOTE ON DOUBLE BaseLLM.__init__:
    BaseLLM.__init__ is called twice per instantiation — once explicitly in
    __new__ and once via the normal __init__ chain. This is NOT a bug: it
    exactly mirrors how plain LLM() behaves on its own LiteLLM fallback path.
    Verified empirically (both LLM() and CleanedLLMWrapper() produce 2 calls).
    Both calls are idempotent — they set the same fields to the same values.
    Do not remove the __new__ call to "fix" this.

PROVIDER TIMEOUTS AND RETRIES (W5, owner design D3, 2026-09-24):
    Cloud wrappers (vertex, gemini) carry a ProviderRetryPolicy: per-try
    timeouts of 60 s, 120 s and 240 s at the default LLM_REQUEST_TIMEOUT_S, and
    this wrapper -- not LiteLLM -- retries timeouts and provider rejections
    (see provider_retry.py). Local (Ollama) wrappers keep LiteLLM's own
    num_retries=3 and its 600 s default timeout.

CREWAI'S SALVAGE CALL (W5.1, owner D8, D12):
    When an agent's answer fails output_pydantic validation, crewai's Converter
    calls llm.call(messages=..., response_model=Model) with no from_task /
    from_agent. crewai would send that through instructor (no timeout, no
    thinking guard, no workflow metadata; instructor retries itself). call()
    sends it instead as one normal response_format call inside the W5 budget,
    on models that enforce a response schema, and a salvage that gave up after
    the W5 retries is not sent again by the Converter's next attempts: one
    budget per salvage. The async path (acall, the Converter's ato_pydantic)
    is not routed: NLRF runs sync kickoff only.
"""

import logging
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

from crewai.llm import LLM
from crewai.llms.retry import _active_llm_rate_limit_retry
from pydantic import BaseModel

from .llm_output_cleaner import LLMOutputCleaner, LLMFormattingMonitor
from .provider_retry import (
    CUT_ANSWER,
    ProviderRetryPolicy,
    RetryBudget,
    attach_report,
    classify_provider_error,
    cut_answer_error,
    provider_retry_delay_s,
    report_of,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# LiteLLM per-call trace callback
# ---------------------------------------------------------------------------

def _workflow_id_from_metadata(kwargs: dict) -> str | None:
    """Read workflow.id off the call's own metadata.

    Preferred over baggage because it travels inside the call kwargs: litellm
    dispatches this callback with executor.submit (litellm/utils.py:1262), and
    contextvars — which OTel baggage is built on — do not cross a thread-pool
    hop. Verified on litellm 1.75.3: metadata passed to completion() arrives
    here as kwargs["litellm_params"]["metadata"].
    """
    try:
        metadata = (kwargs.get("litellm_params") or {}).get("metadata")
        if isinstance(metadata, dict):
            return metadata.get("workflow_id") or None
    except Exception as _exc:
        logger.debug("[LLM_TRACE] metadata unreadable: %s", _exc)
    return None


def _workflow_id_from_baggage() -> str | None:
    """Fallback attribution from OTel baggage.

    Kept rather than deleted: some rows do carry a workflow_id today, and the
    async path that produces them (utils.py:838 awaits async_success_handler
    inline, preserving context) is not fully characterised. It costs one dict
    lookup and can only help.
    """
    try:
        from opentelemetry import baggage
        return baggage.get_baggage("workflow.id")
    except Exception as _exc:
        logger.debug("[LLM_TRACE] baggage unavailable: %s", _exc)
        return None


def _litellm_trace_callback(kwargs: dict, completion_response, start_time: datetime, end_time: datetime) -> None:
    """
    LiteLLM success_callback — writes one row to the trace store per LLM call.

    Fires synchronously after every successful litellm.completion() in the
    calling thread. OTel context is thread-local (Python contextvars), so
    concurrent workflows don't bleed into each other.

    Errors are fully swallowed: a tracing failure must never abort an LLM call.
    """
    try:
        # --- duration ---
        duration_ms = (end_time - start_time).total_seconds() * 1000.0

        # --- model ---
        model: str = kwargs.get("model", "unknown")

        # --- prompt text — serialize messages list as JSON for queryability ---
        prompt_text: str | None = None
        messages = kwargs.get("messages")
        if messages:
            try:
                import json as _json
                prompt_text = _json.dumps(messages, ensure_ascii=False)
            except Exception as _exc:
                logger.warning("[LLM_TRACE] Failed to serialize prompt messages: %s", _exc)

        # --- response text — first choice content ---
        response_text: str | None = None
        try:
            choices = getattr(completion_response, "choices", None)
            if choices:
                msg = getattr(choices[0], "message", None)
                if msg:
                    response_text = getattr(msg, "content", None)
                # Diagnostic: capture finish_reason so we can tell content-filter
                # blocks (finish_reason="content_filter", content=None) apart from
                # genuine empty completions and from MAX_TOKENS/RECITATION.
                finish_reason = getattr(choices[0], "finish_reason", None)
                if response_text is None or response_text == "":
                    logger.warning(
                        "[LLM_TRACE] Empty response: finish_reason=%s model=%s",
                        finish_reason, model,
                    )
        except Exception as _exc:
            logger.warning("[LLM_TRACE] Failed to extract response text: %s", _exc)

        # --- tokens ---
        usage = getattr(completion_response, "usage", None)
        prompt_tokens: int = getattr(usage, "prompt_tokens", 0) or 0
        completion_tokens: int = getattr(usage, "completion_tokens", 0) or 0
        total_tokens: int = getattr(usage, "total_tokens", 0) or (prompt_tokens + completion_tokens)

        # --- cost — LiteLLM calculates this from its own pricing tables ---
        hidden = getattr(completion_response, "_hidden_params", {}) or {}
        cost_usd: float = float(hidden.get("response_cost") or 0.0)

        # --- OTel context — read from the calling thread ---
        # When no parent workflow span exists, synthesize a per-call trace_id so
        # orphan calls (health checks, misc LLM use) don't all collapse into a
        # single "0000..." bucket in the trace DB.
        trace_id_hex = uuid.uuid4().hex
        parent_span_id_hex: str | None = None
        try:
            from opentelemetry import trace as otel_trace
            span_ctx = otel_trace.get_current_span().get_span_context()
            if span_ctx and span_ctx.trace_id:
                trace_id_hex = format(span_ctx.trace_id, "032x")
                parent_span_id_hex = format(span_ctx.span_id, "016x")
        except Exception as _exc:
            logger.warning("[LLM_TRACE] OTel context unavailable: %s", _exc)

        # Metadata first: it rides on the call itself and survives the
        # thread-pool hop this callback is dispatched across. Baggage second.
        workflow_id = _workflow_id_from_metadata(kwargs) or _workflow_id_from_baggage()

        # Each LiteLLM call gets its own span_id so it appears as a distinct row.
        span_id_hex = uuid.uuid4().hex[:16]

        from src.backend.core.trace_store import get_trace_store
        store = get_trace_store()
        if store is None:
            return

        store.insert_litellm_call(
            span_id=span_id_hex,
            trace_id=trace_id_hex,
            parent_span_id=parent_span_id_hex,
            name=f"{model}.litellm",
            model=model,
            prompt_text=prompt_text,
            response_text=response_text,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cost_usd=cost_usd,
            duration_ms=duration_ms,
            workflow_id=workflow_id,
        )
    except Exception as e:
        logger.warning("[LLM_TRACE] callback error (non-fatal): %s", e)


def _register_litellm_callback() -> None:
    """Register _litellm_trace_callback once in litellm.success_callback.

    Skipped entirely when OBSERVABILITY_BACKEND=none so the trace DB file is
    never created for users who opted out of tracing.

    litellm.success_callback is a process-global list. Importing this module
    multiple times (or creating multiple CleanedLLMWrapper instances) must not
    register duplicates — checked by identity before appending.
    """
    try:
        from src.backend.core.config import settings
        if settings.OBSERVABILITY_BACKEND == "none":
            logger.info("[LLM_TRACE] Tracing disabled — LiteLLM callback not registered")
            return

        import litellm
        if _litellm_trace_callback not in litellm.success_callback:
            litellm.success_callback.append(_litellm_trace_callback)
            logger.info("[LLM_TRACE] LiteLLM trace callback registered")
    except Exception as e:
        logger.warning("[LLM_TRACE] Could not register LiteLLM callback (non-fatal): %s", e)


_register_litellm_callback()


class CleanedLLMWrapper(LLM):
    """
    Wrapper around CrewAI's LLM that cleans Action/ActionInput lines.

    Uses LiteLLM as the sole transport layer for ALL providers (Gemini, Ollama,
    OpenAI, Anthropic, etc.). This gives provider independence: switching models
    requires only an env var change, and no provider-specific SDK is imported
    into this codebase.

    WHY __new__ IS OVERRIDDEN:
        LLM.__new__ is a factory method that, for known providers (gemini, openai,
        anthropic, etc.), attempts to import their native SDK class BEFORE checking
        is_litellm. For example, for "gemini/..." models it always runs:
            from crewai.llms.providers.gemini.completion import GeminiCompletion
        This import raises ImportError if crewai[google-genai] is not installed,
        crashing before is_litellm is ever checked. Our __new__ override bypasses
        this entirely — _get_native_provider is never called — so no provider SDK
        needs to be installed. LiteLLM handles all API communication.

    Specifically fixes:
    - 'Action: tool_name` extra text' → 'Action: tool_name'
    - 'Action Input: prefix {...}' → 'Action Input: {...}'

    Provider timeouts and retries: see _call_provider and provider_retry.py.
    """

    def __new__(cls, model: str, **kwargs):
        """Bypass LLM.__new__ factory to always use the LiteLLM path.

        Replicates the LiteLLM fallback path from LLM.__new__ directly, without
        calling _get_native_provider. This prevents any native provider SDK import
        from being attempted regardless of which model/provider is configured.

        Any is_litellm kwarg from the caller is discarded — we always force True.
        """
        kwargs.pop("is_litellm", None)  # caller's value is irrelevant; we always force True
        instance = object.__new__(cls)
        # This replicates LLM.__new__'s LiteLLM fallback path exactly (llm.py line 404-406):
        #   instance = object.__new__(cls)
        #   super(LLM, instance).__init__(...)   ← BaseLLM.__init__ call #1
        #   instance.is_litellm = True
        # BaseLLM.__init__ is then called a second time when Python's normal instantiation
        # runs CleanedLLMWrapper.__init__ → LLM.__init__ → BaseLLM.__init__ (call #2).
        # This double-call is intentional and matches CrewAI's own LLM behaviour —
        # plain LLM() also triggers BaseLLM.__init__ twice via the same mechanism.
        # Verified empirically: both LLM() and CleanedLLMWrapper() produce exactly 2 calls.
        # DO NOT remove this call to "fix" the double-init — doing so would make our wrapper
        # diverge from CrewAI's own instantiation pattern.
        super(LLM, instance).__init__(model=model, is_litellm=True, **kwargs)
        instance.is_litellm = True
        return instance

    def __init__(self, *args, **kwargs):
        """Initialize the wrapper with the same arguments as LLM."""
        super().__init__(*args, **kwargs)
        self._monitor = LLMFormattingMonitor()
        # Watermark for pop_stage_usage(): the value of BaseLLM._token_usage at
        # the last drain. Per-stage usage is the diff against it, NOT a counter
        # maintained by an override of call(). See pop_stage_usage().
        self._stage_baseline = dict(getattr(self, "_token_usage", {}) or {})
        logger.info("🧹 Initialized CleanedLLMWrapper - will clean Action/ActionInput lines")

    # ------------------------------------------------------------------
    # Token/cost accounting
    #
    # Both readers below diff or read crewai's BaseLLM._token_usage, which
    # LLM.call updates synchronously in the calling thread (llm.py ~1361).
    # They are pure READERS — deliberately not an override of call().
    #
    # An accounting wrapper around call() double-counts: crewai retries an
    # unsupported 'stop' parameter with `return self.call(...)` (llm.py:2072),
    # which re-enters the override, so the inner and outer frames each bill the
    # same tokens. It also misses any call that does not go through the
    # override, and it puts a metrics read on the LLM call path, where a
    # failure can take down the call it was only meant to measure.
    # ------------------------------------------------------------------

    _ZERO_USAGE = {"llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                   "tokens": 0, "cost": 0.0}

    def _cost_for(self, prompt_tokens: int, completion_tokens: int) -> float:
        """Price a token count via LiteLLM's tables. 0.0 on any failure.

        Pricing is linear in tokens, so aggregating before pricing is exact for
        a single model.
        """
        if not (prompt_tokens or completion_tokens):
            return 0.0
        try:
            import litellm
            prompt_cost, completion_cost = litellm.cost_per_token(
                model=self.model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
            )
            return round(prompt_cost + completion_cost, 6)
        except Exception as e:
            # Loud enough to notice: a model LiteLLM cannot price reports $0
            # while its tokens report correctly, which reads as "free" on a
            # cost panel rather than as "unknown".
            logger.warning(
                "LLM cost lookup failed for model=%s (%d prompt / %d completion "
                "tokens reported at $0): %s",
                self.model, prompt_tokens, completion_tokens, e,
            )
            return 0.0

    def pop_stage_usage(self) -> dict:
        """Usage accrued since the last drain, priced, and move the watermark.

        Called at each task boundary. Execution is sequential, so everything
        accumulated since the previous drain belongs to the task that just
        finished. Diffing the shared accumulator (rather than counting in an
        override) means a call attributes correctly however it entered — and
        means the planner's wrapper needs no second alias, since it already
        aliases the one _token_usage dict.

        Never raises; returns zeroed usage on any failure.
        """
        try:
            current = self._token_usage
            # max(0, ...) is defensive only: crewai assigns _token_usage once in
            # BaseLLM.__init__ and never resets it. A negative would silently
            # corrupt a panel, so clamp rather than trust.
            prompt = max(0, int(current.get("prompt_tokens", 0) or 0)
                         - int(self._stage_baseline.get("prompt_tokens", 0) or 0))
            completion = max(0, int(current.get("completion_tokens", 0) or 0)
                             - int(self._stage_baseline.get("completion_tokens", 0) or 0))
            calls = max(0, int(current.get("successful_requests", 0) or 0)
                        - int(self._stage_baseline.get("successful_requests", 0) or 0))
            self._stage_baseline = dict(current)
            return {
                "llm_calls": calls,
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "tokens": prompt + completion,
                "cost": self._cost_for(prompt, completion),
            }
        except Exception:
            logger.debug("pop_stage_usage failed", exc_info=True)
            return dict(self._ZERO_USAGE)

    def set_workflow_id(self, workflow_id: str | None) -> None:
        """Label every subsequent LiteLLM call with this workflow_id.

        additional_params is the only attribute crewai's
        _prepare_completion_params forwards untouched to LiteLLM
        (crewai/llm.py:819), so it is the injection point; the value comes back
        to _litellm_trace_callback as kwargs["litellm_params"]["metadata"].

        Without this, llm_traces rows carry a NULL workflow_id and
        bench/run_bench.py's detach_run (DELETE ... WHERE workflow_id = %s)
        cannot match them — bench traces then stay in the live store forever.

        Merges rather than replaces: the Vertex thinking guard also lives in
        additional_params. Never raises — a labelling failure must not cost a
        run.
        """
        try:
            if not workflow_id:
                return
            params = getattr(self, "additional_params", None)
            if params is None:
                return
            metadata = dict(params.get("metadata") or {})
            metadata["workflow_id"] = workflow_id
            params["metadata"] = metadata
        except Exception:
            logger.debug("set_workflow_id failed", exc_info=True)

    def get_workflow_usage(self) -> dict:
        """This wrapper's lifetime usage with cost — the workflow totals.

        Preferred over Crew.calculate_usage_metrics(), which adds the shared LLM
        instance's _token_usage once per agent in the crew and so is only
        correct while the crew stays single-agent (it reported 3x on the old
        3-agent crew). One wrapper per workflow makes this exact regardless of
        crew shape.

        Prices through the same path as pop_stage_usage(), so the workflow total
        and the sum of the per-stage figures agree. Drains nothing. Never
        raises; returns zeroed usage on any failure.
        """
        try:
            u = self._token_usage
            prompt = int(u.get("prompt_tokens", 0) or 0)
            completion = int(u.get("completion_tokens", 0) or 0)
            return {
                "llm_calls": int(u.get("successful_requests", 0) or 0),
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "tokens": prompt + completion,
                "cost": self._cost_for(prompt, completion),
            }
        except Exception:
            logger.debug("get_workflow_usage failed", exc_info=True)
            return dict(self._ZERO_USAGE)

    # True once the Ollama /api/show lookup ran (hit or miss) -- see below.
    _ollama_context_probed = False

    def get_context_window_size(self) -> int:
        """Return the usable context window (crewai applies its 85% ratio).

        Cloud models: crewai's own catalog answers (it understands our
        'provider/model' strings since 1.15). Ollama models are in no catalog,
        so with context_window_size unset we ask Ollama's /api/show ONCE per
        instance and store the FULL window; crewai then returns 85% of it. A
        failed lookup stores nothing (crewai warns and uses its default) and is
        not retried -- the lookup is a 5 s HTTP call.
        """
        if (
            not self.context_window_size
            and self.model.startswith("ollama/")
            and not self._ollama_context_probed
        ):
            self._ollama_context_probed = True
            self._probe_ollama_context_window()
        return super().get_context_window_size()

    def _probe_ollama_context_window(self) -> None:
        """Store Ollama's reported context_length in self.context_window_size."""
        try:
            import requests
            model_name = self.model.split("/", 1)[1]
            # rstrip to handle trailing slash in OLLAMA_API_BASE (e.g. "http://host/")
            base_url = (self.base_url or "http://localhost:11434").rstrip("/")
            response = requests.post(
                f"{base_url}/api/show",
                json={"model": model_name},
                timeout=5,
            )
            if response.status_code == 200:
                model_info = response.json().get("model_info", {})
                # Keys follow the pattern "{architecture}.context_length"
                # e.g. "llama.context_length", "qwen2.context_length"
                ctx_length = next(
                    (v for k, v in model_info.items()
                     if k.endswith(".context_length")),
                    None,
                )
                if ctx_length:
                    self.context_window_size = int(ctx_length)
                    logger.debug(
                        f"🪟 Context window for '{self.model}': "
                        f"{self.context_window_size} tokens (source: Ollama API)"
                    )
                else:
                    logger.warning(
                        f"⚠️ Ollama /api/show returned no context_length key "
                        f"for '{model_name}' — falling back to CrewAI defaults"
                    )
            else:
                logger.warning(
                    f"⚠️ Ollama /api/show returned HTTP {response.status_code} "
                    f"for '{model_name}' — falling back to CrewAI defaults"
                )
        except Exception as e:
            logger.warning(
                f"⚠️ Failed to query Ollama API for context window of "
                f"'{self.model}' (type={type(e).__name__}, detail={e}) "
                f"— falling back to CrewAI defaults"
            )

    # Per-try timeouts + retries for cloud providers (W5). get_llm sets it on
    # vertex/gemini instances; the class default None (local Ollama, or any
    # wrapper built another way) means one crewai call per attempt, as before W5.
    _provider_retry: ProviderRetryPolicy | None = None

    # Backoff for empty-response retries: 0.5s * 2^retry_idx, capped at 5s.
    # Worst-case extra latency at default max_retries=1: 0.5s.
    _EMPTY_RETRY_BASE_SECONDS = 0.5
    _EMPTY_RETRY_CAP_SECONDS = 5.0

    # W5.1 B-lite (owner D12): the give-up of this wrapper's PREVIOUS call(), kept
    # only when that call was a routed salvage whose W5 retries gave up on a
    # provider error or was cut twice -- (the salvage's response model, the exception it raised).
    # A Pydantic private attribute on crewai 1.15: BaseLLM.__init__ (which __new__
    # calls) gives every instance its own None. Never shared: the planner and
    # assembler wrappers alias only _monitor and _token_usage (agents.py), and each
    # dryrun repair round builds fresh wrappers (dryrun_service.py).
    _salvage_give_up: tuple[type, BaseException] | None = None

    def call(self, messages, *args, **kwargs) -> str:
        """Run _call_cleaned with crewai's own 429 retry loop switched off.

        crewai >=1.15 wraps every subclass-defined call() (base_llm.py
        __init_subclass__) and the LLM.call we reach through super() in
        run_with_rate_limit_retry: 3 tries each, so one always-429 call sent 15
        requests while our 5-try report said 5. The marker below keeps crewai from
        wrapping this method; the contextvar makes its wrapper around super().call()
        run once. Our budget (provider_retry.py) is then the only 429 retry.

        A salvage call from crewai's Converter (see _salvage_response_model) is sent
        as a normal response_format call for its duration, inside the same
        contextvar scope; every other call goes straight to _call_cleaned, unchanged.

        One budget per salvage (owner D12, "B-lite"): the Converter retries any
        error up to 3 times, back to back. When this wrapper's previous call() was
        a salvage for the same model that gave up after W5's retries (its exception
        carries a retry report) or was cut at the length limit, the next one re-raises that same exception at once
        instead of spending another budget. Any other call clears the memory, and so
        does a salvage that ends any other way (an answer, a fatal error). The memory
        also answers a SECOND Converter run: after a guardrail retry crewai exports the
        new answer (task.py:1602) and, when the guardrail then passes, exports it again
        (task.py:1549) with no LLM call in between; NLRF's guardrails return
        (True, str) (tasks.py:171, 204, 212), so that second salvage re-raises the
        stored give-up at once (one budget saved; 1.15.44 swallows both, same outcome).
        """
        token = _active_llm_rate_limit_retry.set(True)
        try:
            salvage_model = self._salvage_response_model(kwargs)
            remembered, self._salvage_give_up = self._salvage_give_up, None
            if salvage_model is None:
                return self._call_cleaned(messages, *args, **kwargs)
            if remembered is not None and remembered[0] is salvage_model:
                self._salvage_give_up = remembered
                logger.warning(
                    "[LLM_RETRY] %s: salvage call not sent again; the previous attempt gave up "
                    "after the provider retries (%s) (workflow %s)", self.model, type(remembered[1]).__name__,
                    (self.additional_params.get("metadata") or {}).get("workflow_id"),
                )
                raise remembered[1]
            kwargs.pop("response_model")
            previous_format = self.response_format
            self.response_format = salvage_model
            try:
                return self._call_cleaned(messages, *args, **kwargs)
            except Exception as exc:
                if report_of(exc) is not None or CUT_ANSWER in str(exc):
                    self._salvage_give_up = (salvage_model, exc)
                raise
            finally:
                self.response_format = previous_format
        finally:
            _active_llm_rate_limit_retry.reset(token)

    call._crewai_rate_limit_wrapped = True  # type: ignore[attr-defined]

    def _salvage_response_model(self, kwargs: dict) -> type | None:
        """The Pydantic model of a crewai salvage call to send as a schema call, else None.

        crewai's Converter calls llm.call(messages=..., response_model=Model) and
        passes neither from_task nor from_agent (crewai/utilities/converter.py:103-106).
        The agent executor always passes both keys (utilities/agent_utils.py:766-773),
        and crewai's unsupported-'stop' re-entry (llm.py:2072-2080) passes them as
        None, so key PRESENCE decides: exactly the complement of the scoped
        response_model pop in _call_cleaned, and the two compose. Only models
        LiteLLM says enforce a response schema are routed; others keep crewai's path.
        """
        response_model = kwargs.get("response_model")
        if response_model is None:
            return None
        if "from_task" in kwargs or "from_agent" in kwargs:
            return None
        try:
            from litellm.utils import supports_response_schema
            if not supports_response_schema(model=self.model):
                return None
        except Exception:
            logger.warning("Response-schema check failed for %s; salvage call left to crewai",
                           self.model, exc_info=True)
            return None
        return response_model

    def _prepare_completion_params(self, messages, tools=None, skip_file_processing=False):
        """crewai's request params, with a Gemini route's schema class sent as litellm's strict dict.

        Built from self.response_format at call time (crewai/llm.py:808), so the planner, the
        assembler and a routed salvage (call() swaps self.response_format) all get it; call and
        acall both come here. self.response_format itself stays the class.
        """
        params = super()._prepare_completion_params(messages, tools, skip_file_processing)
        schema = params.get("response_format")
        # Strict schema (every field required, nullable): for a class, litellm 1.105.3's Gemini override
        # sends the raw model_json_schema() (2 of 9 step fields required) and gemini-3.8-flash folds the
        # plan into one step (probe, 45 calls each: 16 folded or timed out raw, 0 strict, p = 6.0e-6).
        # shortcut: remove when litellm ships a fix — BerriAI/litellm#34943 (PR #38255)
        # Gemini family only, read on the routed string: Vertex also serves Claude / Llama / Mistral, which litellm converts its own way.
        # Every OpenRouter route too: OpenAI-style strict json_schema needs every field required.
        if (isinstance(schema, type) and issubclass(schema, BaseModel)
                and (self.model.startswith(("gemini/", "openrouter/"))
                     or (self.model.startswith("vertex_ai/") and "gemini" in self.model.lower()))):
            try:
                from litellm.utils import type_to_response_format_param
                params["response_format"] = type_to_response_format_param(schema)
            except Exception:
                logger.warning("Could not build the strict schema for %s on %s; sending the class",
                               schema.__name__, self.model, exc_info=True)
        return params

    # Why the provider ended the last answer, as LiteLLM names it for every provider ("stop", "length", …).
    _finish_reason: str | None = None

    def _extract_finish_reason_and_response_id(self, response_or_chunk):
        """crewai reads it from every response and only puts it on its events; keep it for _call_cleaned."""
        reason, response_id = super()._extract_finish_reason_and_response_id(response_or_chunk)
        self._finish_reason = reason
        return reason, response_id

    def _call_cleaned(self, messages, *args, **kwargs) -> str:
        """
        CrewAI LLM.call wrapper. Applies Action/ActionInput cleaning and retries
        on empty responses (None / "" / whitespace), which Vertex AI Gemini —
        notably gemini-3.5-flash — emits intermittently with finish_reason=stop.
        An answer cut at the provider's length limit (finish_reason=length) is asked again like an
        empty one: half a test can pass on any page. When the last one is cut too the call raises
        cut_answer_error, which crewai does not repeat (it asks 5 more times for an empty answer).
        Tool results in `messages` are reused on retry (no tool re-invocation).

        Pass-through:
          • Provider errors: a cloud wrapper retries timeouts and rejections per its policy (_call_provider); everything else propagates unchanged.
          • Non-string non-None returns (structured tool calls) skip retry and cleaning.
          • If every attempt empties, the empty result is returned so CrewAI raises
            EmptyLLMResponseError after one more ask of its own — failures are loud, never silent.
        """
        # crewai >=1.10 maps task.output_pydantic onto response_model (agent/core.py:1407,
        # 1451) and the agent executor forwards it here. LLM._handle_non_streaming_response
        # (llm.py:1309) then routes the whole agent call through `instructor` for a litellm
        # LLM. On that path nothing but model/response_model/messages reaches LiteLLM: the
        # Vertex thinking guard, num_retries, our per-try timeout (self.timeout), api_key
        # and base_url are dropped, native response_format becomes TOOLS-mode function
        # calling, and the token accumulator can read zero. Strip it — but ONLY on the
        # agent-executor path. crewai's Converter (utilities/converter.py:103, the salvage
        # step when the model's raw text fails validation) also passes response_model. For a
        # model that enforces a response schema (vertex/gemini) call() has already made it
        # a native schema call (_salvage_response_model); any other model still relies on
        # instructor here, and stripping it costs extra LLM calls and then raises
        # ConverterError. The executor always passes from_task/from_agent
        # (utilities/agent_utils.py:766-772); the Converter passes neither. The pop also
        # strips response_model for planner_observer.py:159 and agent_executor.py:2815;
        # our agents (agents.py) set no planning, so neither path is reached.
        if "from_task" in kwargs or "from_agent" in kwargs:
            kwargs.pop("response_model", None)

        from src.backend.core.config import settings  # lazy import: avoids circular import
        max_retries = settings.LLM_EMPTY_RESPONSE_MAX_RETRIES
        # One budget per call(): the empty-response retries below share its deadline.
        budget = self._provider_retry.new_budget() if self._provider_retry else None

        result = None
        saw_empty = cut = False

        for attempt in range(max_retries + 1):
            self._finish_reason = None
            result = self._call_provider(budget, messages, *args, **kwargs)
            cut = self._finish_reason == "length" and (result is None or isinstance(result, str))
            if cut:
                logger.warning("[LLM_RETRY] %s: the answer was cut at the length limit after %d characters "
                               "(signal: cut-answer)", self.model, len(result or ""))
                result = ""

            # Structured tool-call response (e.g. function-calling object) — pass through.
            if result is not None and not isinstance(result, str):
                if saw_empty:
                    self._monitor.log_empty_recovery()
                    logger.info(
                        "[LLM_RETRY] Recovered (non-string result) on attempt %d/%d (model=%s).",
                        attempt + 1, max_retries + 1, self.model,
                    )
                self._monitor.log_response(was_cleaned=False)
                return result

            # "0" / "{}" / "False" are valid content; only None/""/whitespace are empty.
            is_empty = result is None or not result.strip()

            if not is_empty:
                if saw_empty:
                    self._monitor.log_empty_recovery()
                    logger.info(
                        "[LLM_RETRY] Recovered on attempt %d/%d (model=%s, content length=%d).",
                        attempt + 1, max_retries + 1, self.model, len(result),
                    )
                break

            saw_empty = True

            out_of_time = budget is not None and budget.next_timeout_s() is None
            if attempt >= max_retries or out_of_time:
                self._give_up_on_empty(attempt + 1, out_of_time, cut)
                break

            backoff_seconds = min(
                self._EMPTY_RETRY_BASE_SECONDS * (2 ** attempt),
                self._EMPTY_RETRY_CAP_SECONDS,
            )
            logger.warning(
                "[LLM_RETRY] %s response from %s on attempt %d/%d; "
                "retry %d/%d after %.0fms backoff.",
                "Cut" if cut else "Empty", self.model,
                attempt + 1, max_retries + 1,
                attempt + 1, max_retries,
                backoff_seconds * 1000,
            )
            time.sleep(backoff_seconds)
            # The backoff may have spent the budget's last usable seconds: ask again
            # right before the next try, so no try ever starts without a timeout.
            if budget is not None and budget.next_timeout_s() is None:
                self._give_up_on_empty(attempt + 1, True, cut)
                break
            self._monitor.log_empty_retry()

        # Empty result after all retries → return as-is, CrewAI surfaces the error.
        if not isinstance(result, str):
            self._monitor.log_response(was_cleaned=False)
            return result

        # Whitespace-only ("   ", "\n") is empty for our purposes but CrewAI
        # treats only a falsy answer as empty (agent_utils.py:546-550). Normalise so a
        # persistent whitespace-only response fails loudly instead of being formatted.
        if not result.strip():
            self._monitor.log_response(was_cleaned=False)
            if cut:
                raise cut_answer_error(self.model)
            return ""

        cleaned = LLMOutputCleaner.clean_output(result)
        was_cleaned = cleaned != result
        if was_cleaned:
            logger.debug(f"🧹 Cleaned LLM response (length: {len(result)} → {len(cleaned)})")
        self._monitor.log_response(was_cleaned=was_cleaned)
        return cleaned

    def _call_provider(self, budget: RetryBudget | None, messages, *args, **kwargs):
        """One crewai LLM.call; with a budget, retried per the provider policy.

        The timeout is set per try on self.timeout, which crewai forwards to
        litellm.completion on every call (crewai/llm.py:797). A failed try never
        reaches crewai's token accounting (llm.py:1356-1361) or the LiteLLM
        success callback, so nothing here can double-count. The exception that
        ends the call is re-raised UNCHANGED: crewai passes litellm.* errors
        straight through, but re-runs the whole task on any other type.
        """
        if budget is None:
            return super().call(messages, *args, **kwargs)
        workflow_id = (self.additional_params.get("metadata") or {}).get("workflow_id")
        # A try only ever starts on a timeout the budget granted with no sleep
        # since. A fresh budget has its whole deadline (30 s or more) left, and
        # call() asks again right after its empty-retry backoff, so None here can
        # only mean the clock crossed MIN_TRY_S in the instant since call() asked.
        # Fail closed: start no try; call() takes the missing content as empty and
        # gives up. Inside the loop, _wait_for_next_try asks after every backoff.
        timeout_s = budget.next_timeout_s()
        if timeout_s is None:
            logger.warning(
                "[LLM_RETRY] %s: no time left in this call's budget; no try started "
                "(workflow %s)", self.model, workflow_id,
            )
            return None
        while True:
            budget.start_try(timeout_s)
            self.timeout = timeout_s
            try:
                return super().call(messages, *args, **kwargs)
            except Exception as exc:
                kind = classify_provider_error(exc)
                if kind == "fatal":
                    raise
                timeout_s = self._wait_for_next_try(budget, exc, kind, timeout_s, workflow_id)
                if timeout_s is None:
                    self._monitor.log_provider_failure()
                    attach_report(exc, budget.report(self.model, exc))
                    logger.error(
                        "[LLM_RETRY] %s gave up after %d tries (%d timed out, %d rejected): %s "
                        "(workflow %s)", self.model, budget.tries, budget.timeouts,
                        budget.rejections, type(exc).__name__, workflow_id,
                    )
                    raise

    def _wait_for_next_try(self, budget: RetryBudget, exc: Exception, kind: str,
                           timeout_s: float, workflow_id: str | None) -> float | None:
        """Count one retryable failed try, wait out its backoff, and return the
        next try's timeout -- or None when the call must give up.

        The budget is asked again AFTER the sleep: a backoff granted with just
        enough time left can overrun it, and no try may start without a timeout.
        """
        if kind == "timeout":
            self._monitor.log_provider_timeout()
        else:
            self._monitor.log_provider_rejection()
        wait_s = budget.record_failure(kind, provider_retry_delay_s(exc))
        if wait_s is None:
            return None
        logger.warning(
            "[LLM_RETRY] %s try %d %s (%s, per-try timeout %.0f s); retrying in %.1f s "
            "(workflow %s)", self.model, budget.tries,
            "timed out" if kind == "timeout" else "was rejected",
            type(exc).__name__, timeout_s, wait_s, workflow_id,
        )
        if wait_s:
            time.sleep(wait_s)
        return budget.next_timeout_s()

    def _give_up_on_empty(self, attempts: int, out_of_time: bool, cut: bool) -> None:
        """Count and log a call whose every attempt came back empty or cut (`cut`: the last one)."""
        self._monitor.log_empty_failure()
        logger.error(
            "[LLM_RETRY] %s response from %s through %d attempt(s)%s; giving up. "
            "Workflow totals — retries: %d, recoveries: %d, failures: %d.",
            "Cut" if cut else "Empty", self.model, attempts,
            " (no time left in this call's budget)" if out_of_time else "",
            self._monitor.empty_response_retries,
            self._monitor.empty_response_recoveries,
            self._monitor.empty_response_failures,
        )


def get_llm(model_provider: str, model_name: str, api_key: Optional[str] = None,
            response_format=None):
    """
    Get a CleanedLLMWrapper instance for the given provider and model.

    Works for all LiteLLM-supported providers via a single wrapper class:
    - Gemini  (Google AI Studio):  model_provider="gemini", model_name="gemini-2.5-flash"
    - Vertex  (Google Cloud):      model_provider="vertex", model_name="gemini-2.5-flash"
    - Local   (Ollama):            model_provider="local",  model_name="qwen2.5-coder:14b"

    model_name is always the bare model name (no provider prefix). This function
    derives the correct LiteLLM-routable string automatically:
        gemini  → "gemini/gemini-2.5-flash"
        vertex  → "vertex_ai/gemini-2.5-flash"
        local   → "ollama/qwen2.5-coder:14b"

    The returned instance:
    - Calls LiteLLM under the hood (__new__ override bypasses CrewAI's native
      provider factory entirely — no provider SDK needs to be installed)
    - Cleans 'Action: tool_name` extra text' → 'Action: tool_name'
    - Cleans 'Action Input: prefix {...}' → 'Action Input: {...}'
    - Cloud (vertex/gemini/openrouter): per-try timeouts of 1x/2x/4x LLM_REQUEST_TIMEOUT_S and wrapper-owned retries (provider_retry.py); local: LiteLLM's num_retries=3 and no timeout
    - Tracks all responses via self._monitor (per-instance, never shared across workflows)

    Args:
        model_provider: "gemini" for Google AI Studio, "vertex" for Vertex AI,
                        "local" for Ollama, "openrouter" for OpenRouter. Any other value raises ValueError.
        model_name: Bare model name without provider prefix (e.g. "gemini-2.5-flash",
                    "qwen2.5-coder:14b"). The provider prefix is prepended here.
        api_key: API key for Gemini models (optional, falls back to GEMINI_API_KEY
                 env var) or OpenRouter (falls back to OPENROUTER_API_KEY).
                 Not used for Vertex AI or local Ollama models.
        response_format: Optional Pydantic model class for provider-enforced
                 structured output (Task 22). Forwarded to the wrapper ONLY
                 when LiteLLM's capability table says the routed model supports
                 response schemas (vertex/gemini: yes; ollama: no) — otherwise
                 silently dropped so unsupported providers keep the legacy
                 free-text contract with the guardrail salvage net.

    Returns:
        CleanedLLMWrapper instance ready for use with CrewAI agents

    Raises:
        ValueError: If model_provider is not one of: "gemini", "vertex", "local", "openrouter".
    """
    # Provider→prefix routing and Ollama api_base resolution live in
    # llm_provider_routing.py so the same logic is reused by the learning
    # system's conflict-detection triggers (which call litellm.completion()
    # directly and cannot use CleanedLLMWrapper — it would apply CrewAI's
    # Action/ActionInput cleaner to a JSON-only response).
    from .llm_provider_routing import (
        PROVIDER_PREFIXES,
        resolve_model_string,
        resolve_completion_kwargs,
        resolve_thinking_kwargs,
    )
    from src.backend.core.config import settings  # lazy import: avoids circular import

    if model_provider not in PROVIDER_PREFIXES:
        raise ValueError(
            f"Unsupported model_provider: '{model_provider}'. "
            f"Must be one of: {sorted(PROVIDER_PREFIXES)}. "
            f"Check your MODEL_PROVIDER environment variable."
        )

    routed_model = resolve_model_string(model_provider, model_name)

    from .model_map_fallback import ensure_model_entry
    ensure_model_entry(model_provider, routed_model)

    # Task 22 provider gate: only forward response_format where the routed
    # model actually supports schema enforcement — CrewAI raises ValueError at
    # call time otherwise (crewai llm.py supports_response_schema check).
    if response_format is not None:
        try:
            from litellm.utils import supports_response_schema
            if not supports_response_schema(model=routed_model):
                logger.info(
                    f"📋 response_format requested but {routed_model} has no "
                    f"schema support — using legacy free-text contract"
                )
                response_format = None
        except Exception as e:
            logger.warning(
                f"📋 response_format capability check failed for {routed_model} "
                f"({type(e).__name__}: {e}) — using legacy free-text contract"
            )
            response_format = None
    # Omit the kwarg entirely when unset so the wrapper call shape (and the
    # tests asserting it) stays identical for legacy callers.
    schema_kwargs = {"response_format": response_format} if response_format is not None else {}

    if model_provider == "local":
        # LiteLLM routes "ollama/<model>" to the Ollama HTTP API.
        # OLLAMA_API_BASE env var controls the server URL:
        #   Local dev (no Docker): http://localhost:11434  (default)
        #   Docker Desktop Mac/Win: http://host.docker.internal:11434
        #   Docker on Linux:        http://172.17.0.1:11434
        ollama_base_url = resolve_completion_kwargs("local")["api_base"]
        logger.info(
            f"🧹 Creating CleanedLLMWrapper for local model: {routed_model} "
            f"at {ollama_base_url}"
        )
        return CleanedLLMWrapper(
            model=routed_model,
            base_url=ollama_base_url,
            is_litellm=True,  # No routing effect — __new__ override bypasses LLM.__new__
                              # entirely. Kept for documentation clarity only.
            num_retries=3,    # LiteLLM internal retry for transient API errors.
            **schema_kwargs,
        )

    if model_provider == "vertex":
        # Auth is handled automatically: VERTEXAI_CREDENTIALS, VERTEXAI_PROJECT,
        # and VERTEXAI_LOCATION are read from os.environ by LiteLLM (loaded via python-dotenv).
        logger.info(f"🧹 Creating CleanedLLMWrapper for Vertex AI model: {routed_model}")
        llm = CleanedLLMWrapper(
            model=routed_model,
            num_retries=0,    # The wrapper retries (W5); LiteLLM's own retries would
                              # re-send 400/401s with no wait. 0 == unset for LiteLLM.
            is_litellm=True,
            **schema_kwargs,
        )
        llm._provider_retry = ProviderRetryPolicy(settings.LLM_REQUEST_TIMEOUT_S)
        # The thinking guard itself lives in llm_provider_routing so that every
        # LiteLLM call site reads one rule — see resolve_thinking_kwargs for why
        # it carries thinkingConfig rather than `thinking`, why it is gated on
        # the model family, and why it must be handed the routed model string.
        #
        # It has to land in additional_params post-construction: crewai's
        # LLM.__init__ has its own same-named `thinking` param (Anthropic-
        # oriented) that is never stored or forwarded, so passing it as a
        # constructor kwarg above would silently no-op. additional_params is the
        # only attribute _prepare_completion_params forwards untouched to LiteLLM.
        llm.additional_params.update(
            resolve_thinking_kwargs(model_provider, routed_model)
        )
        return llm

    if model_provider == "openrouter":
        # OpenAI-compatible; LiteLLM builds the body (litellm/llms/openrouter/chat/transformation.py).
        logger.info(f"🧹 Creating CleanedLLMWrapper for OpenRouter model: {routed_model}")
        llm = CleanedLLMWrapper(
            api_key=api_key or os.getenv("OPENROUTER_API_KEY"),
            model=routed_model,
            num_retries=0,    # The wrapper retries (W5) — see the vertex branch.
            is_litellm=True,
            **schema_kwargs,
        )
        llm._provider_retry = ProviderRetryPolicy(settings.LLM_REQUEST_TIMEOUT_S)
        # OPENROUTER_MODEL_SETTINGS' body and omit from the one shared rule (additional_params: see the vertex branch).
        llm.additional_params.update(resolve_thinking_kwargs(model_provider, routed_model))
        return llm

    # model_provider == "gemini" — Google AI Studio.
    # is_litellm=True has no routing effect — CleanedLLMWrapper.__new__ bypasses
    # LLM.__new__ entirely. Kept for documentation clarity only.
    logger.info(f"🧹 Creating CleanedLLMWrapper for Gemini model: {routed_model}")
    llm = CleanedLLMWrapper(
        api_key=api_key or os.getenv("GEMINI_API_KEY"),
        model=routed_model,
        num_retries=0,    # The wrapper retries (W5) — see the vertex branch.
        is_litellm=True,
        **schema_kwargs,
    )
    llm._provider_retry = ProviderRetryPolicy(settings.LLM_REQUEST_TIMEOUT_S)
    return llm
