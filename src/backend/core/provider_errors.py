"""Turn provider misconfiguration into an instruction the user can act on.

A first run fails far more often on setup than on anything Mark 1 does: an unset
API key, a credentials.json the container cannot see, a Google Cloud project
without billing or without the Vertex AI API switched on. litellm surfaces all of
these as a nested google.rpc JSON blob, which the SSE stream forwarded verbatim —
so the most common newcomer mistake produced ~15 lines of `@type:
type.googleapis.com/google.rpc.ErrorInfo` and no hint about which setting was
wrong or which file to edit.

Every pattern here was matched against a real captured litellm exception, not a
guess. Any other answer of Google's is shown in Google's own words, without the
names of the project and the account (owner, 2026-12-28). Anything else returns
None so the caller keeps its existing message — a wrong diagnosis is worse than a
raw one. An OpenRouter answer is read by
its HTTP status, never by its text: the text can quote the host behind OpenRouter
(a Google host's "API key not valid" is not about the user's key).

Referenced by: services/workflow_service.py, services/dryrun_service.py.
Depends on: core/config.py, core/secret_redaction.py, crew_ai/provider_retry.py (the retry
report, the per-day quota test, the cut-answer words), litellm (exception classes), re.
"""
import json
import re

import litellm

from src.backend.core.config import settings
from src.backend.core.secret_redaction import redact_secrets
from src.backend.crew_ai.provider_retry import CUT_ANSWER, names_per_day_quota, report_of

_ENV_FILE = "src/backend/.env"


def _ai_studio_key() -> str:
    return (
        "Google AI Studio rejected the API key. Set a valid GEMINI_API_KEY in "
        f"{_ENV_FILE} — create one free at https://aistudio.google.com/apikey — "
        "then restart with: docker compose up -d"
    )


def _vertex_credentials() -> str:
    return (
        "Vertex AI credentials could not be loaded. Check that credentials.json "
        "exists in the repo root and that you started the stack with the Vertex "
        "overlay, which mounts it into the container:\n"
        "  docker compose -f docker-compose.yml -f docker-compose.vertex.yml up -d\n"
        "Run bash setup_google_vertexAI.sh to create the key if you have not yet."
    )


def _vertex_api_disabled() -> str:
    return (
        "The Vertex AI API is not enabled on this Google Cloud project. Enable it "
        "with:\n  gcloud services enable aiplatform.googleapis.com --project=YOUR_PROJECT_ID\n"
        f"and confirm VERTEXAI_PROJECT in {_ENV_FILE} names that project."
    )


def _vertex_billing() -> str:
    return (
        "This Google Cloud project needs billing enabled before Vertex AI will "
        "serve requests. Enable it at "
        "https://console.cloud.google.com/billing, then retry. Check that "
        f"VERTEXAI_PROJECT in {_ENV_FILE} names the project you expect."
    )


def _daily_quota() -> str:
    return (
        "The model provider's daily quota for this model is used up, so retrying now "
        "will not help. Per-day quotas reset once a day (Google AI Studio's free tier "
        "at midnight Pacific time). To keep going now, use a key or project with more "
        f"quota, or switch MODEL_PROVIDER in {_ENV_FILE} to a provider with quota left."
    )


def _rate_limited(provider: str | None = None) -> str:
    """The per-minute rate-limit sentence for the run's provider (W5.1 Task 2b).

    provider is run_agentic_workflow's model_provider ("vertex", "gemini" or
    "local"). It is never read from exc.llm_provider -- LiteLLM labels Google AI
    Studio errors "vertex_ai" too -- nor from settings, because a caller may pass
    another provider for one run. Only a Google AI Studio user is told to switch
    to Vertex; a Vertex user is told to wait, then to use the global endpoint
    unless their data must stay in one region; anyone else gets no provider
    advice, because advice about the wrong provider is worse than none. Google's
    Standard PayGo page says a 429 on these models is shared-capacity
    contention, not a fixed quota, so there is no quota to request; Google
    recommends the global endpoint. Google says the global endpoint gives no
    data-residency guarantee. No paid Google product is suggested (owner: users
    stay on free or minimal-cost tiers).
    """
    if provider == "vertex":
        return (
            "Vertex AI is out of capacity for this model right now (HTTP 429). "
            "Wait a minute and try again. If it keeps happening, set "
            f"VERTEXAI_LOCATION in {_ENV_FILE} to global unless your data must "
            "stay in one region (Google then routes requests to whichever region "
            "has capacity)."
        )
    if provider == "gemini":
        return (
            "The model provider rate-limited this request (quota exceeded). Wait a "
            "moment and try again. If it keeps happening, the free tier is likely too "
            "small for back-to-back runs — switch MODEL_PROVIDER to vertex in "
            f"{_ENV_FILE}, or request more quota."
        )
    return (
        "The model provider rate-limited this request (quota exceeded). Wait a "
        "moment and try again."
    )


def _cut_answer() -> str:
    return (
        "The AI model stopped in the middle of its answer, and an unfinished answer is never "
        "used. Try again. If it keeps happening, ask for fewer steps in one test, or set "
        f"another model in {_ENV_FILE}."
    )


def _openrouter_status(exc: BaseException, provider: str | None = None) -> int | None:
    """The HTTP status OpenRouter answered with; None for any other error.

    LiteLLM 1.105.3 gives an error inside an HTTP 200 the same classes and status. APIConnectionError (its
    catch-all) and APIResponseValidationError (our cut answer) carry a 500 that OpenRouter never sent.
    """
    if (not hasattr(exc, "llm_provider") or "openrouter" not in (exc.llm_provider, provider)
            or isinstance(exc, (litellm.APIConnectionError, litellm.APIResponseValidationError))):
        return None
    status = getattr(exc, "status_code", None)
    return status if isinstance(status, int) else None


def _openrouter_refused(status: int | None) -> str | None:
    """What to check when OpenRouter refused the request, for whoever runs this Mark 1. No paid way out is
    suggested without the free one (owner: users stay on free or minimal-cost tiers)."""
    whose = "This is not a fault in your test description: whoever runs this Mark 1 should check"
    free = (
        "The free way out is MODEL_PROVIDER=gemini with a Gemini model in ONLINE_MODEL and a free Google AI Studio "
        "key in GEMINI_API_KEY (https://aistudio.google.com/apikey)."
    )
    restart = f"After a change in {_ENV_FILE}, restart with: docker compose up -d."
    if status == 401:
        return (
            f"OpenRouter rejected the API key (HTTP 401). {whose} OPENROUTER_API_KEY in {_ENV_FILE}. {free} {restart}"
        )
    if status == 402:
        return (
            f"OpenRouter refused this request (HTTP 402): the credit or the key's limit is used up. {whose} both on "
            f"openrouter.ai, and that OPENROUTER_API_KEY in {_ENV_FILE} is the right key. {free} {restart}"
        )
    if status == 403:   # also OpenRouter's content check, so no word on whose fault it is
        return (
            "OpenRouter refused this request (HTTP 403): the key's limit is used up, the key may not use this model, or a "
            "check of the content refused it. Whoever runs this Mark 1 should check the key's limit and rights on "
            f"openrouter.ai, and that OPENROUTER_API_KEY in {_ENV_FILE} is the right key. {free} {restart}"
        )
    if status == 404:
        return (
            f"OpenRouter has no host that can serve this request (HTTP 404). {whose} the model id in ONLINE_MODEL "
            f"and OPENROUTER_MODEL, the hosts and options OPENROUTER_MODEL_SETTINGS gives it, all in {_ENV_FILE}, and the "
            f"account's privacy settings on openrouter.ai. {restart}"
        )
    return None


# A bare "429" substring is NOT a rate limit: run ids and token counts contain it
# ("Workflow 429abc-...", "completion_tokens=4290"), and mislabelling those tells
# the user to sit and wait while the real fault goes unmentioned. Require either
# rate-limit vocabulary or 429 in an actual status-code position.
_RATE_LIMITED = re.compile(
    r"ratelimiterror"
    r"|resource[_ ]exhausted"
    r"|quota[_ ]exceeded|exceeded your current quota"
    r"|429\s*too\s*many\s*requests"
    r"|(?:code|status)\D{0,12}429\b",
    re.IGNORECASE,
)

# Ordered: the first match wins, so the more specific causes come first.
# Each entry is (predicate, message builder).
_RULES = (
    (lambda t: "API_KEY_INVALID" in t or "api key not valid" in t.lower(), _ai_studio_key),
    (lambda t: "unable to load vertex credentials" in t.lower(), _vertex_credentials),
    (lambda t: "requires billing to be enabled" in t.lower(), _vertex_billing),
    (lambda t: "SERVICE_DISABLED" in t
               or "has not been used in project" in t.lower()
               or "vertex ai api has not been used" in t.lower(), _vertex_api_disabled),
    # Google AI Studio per-day quota. Body shape from published real 429s
    # (inspect_ai#5526, vercel/ai#18627), replayed through litellm 1.75.3 — not
    # captured from our own traffic (we run vertex). Above _rate_limited: a
    # per-day 429 matches that pattern too, and "wait a moment" is wrong here.
    (names_per_day_quota, _daily_quota),
    (lambda t: bool(_RATE_LIMITED.search(t)), _rate_limited),
    (lambda t: CUT_ANSWER in t, _cut_answer),
)


def friendly_setup_error(exc: BaseException, provider: str | None = None) -> str | None:
    """Return an actionable message for a known setup failure, else None.

    provider is the run's model_provider ("vertex", "gemini", "local", "openrouter" or None);
    only the rate-limit sentence (see _rate_limited) and OpenRouter's refusals depend on it.
    Any other OpenRouter status but 429 gets None, whatever its text quotes: a 5xx is friendly_provider_error's.
    """
    status = _openrouter_status(exc, provider)
    refused = _openrouter_refused(status)
    if status is not None and status != 429:
        return refused
    text = str(exc)
    if not text:
        return None
    for matches, build in _RULES:
        if matches(text):
            message = build(provider) if build is _rate_limited else build()
            # The raw text is never interpolated into the reply, but redact anyway
            # so a future message that quotes context cannot leak a key.
            return redact_secrets(message)
    return None


# The error body Google answers with; its text comes with a code and a status.
_GOOGLE_ERROR = re.compile(
    r'"code":\s*(\d{3}),\s*"message":\s*"((?:[^"\\]|\\.)+)",\s*"status":\s*"[A-Z_]+"')
# Whose project, account or call it was: for the server log, not for the page.
_HIDDEN = "[hidden]"
_IDENTITIES = (
    (re.compile(r"(https?://[^\s?#]+)[?#]\S*"), r"\1"),
    (re.compile(r"\bprojects/[\w.:-]*\w"), _HIDDEN),
    (re.compile(r"(\bproject\s*[:=#]\s*#?|\bresource project\s+['\"]?)(?!\[|is\b)[\w:.-]*\w", re.IGNORECASE), rf"\1{_HIDDEN}"),
    (re.compile(r"(\bproject\s+['\"]?)(?=[\w:.-]*[-\d])[\w:.-]*\w", re.IGNORECASE), rf"\1{_HIDDEN}"),
    (re.compile(r"[\w.+-]+@[\w.-]*\w"), _HIDDEN),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b|\b[0-9a-f]{1,4}(?::[0-9a-f]{0,4}){3,7}|\b[0-9a-f]{1,4}::[0-9a-f]{1,4}\b", re.IGNORECASE), _HIDDEN),
    (re.compile(r"\b[0-9A-F]{6}(?:-[0-9A-F]{6}){2}\b"), _HIDDEN),  # a billing account
    (re.compile(r"[\w-]*\d{9}[\w-]*"), _HIDDEN),  # a shorter number may be the limit the user has to know
)


def _provider_words(exc: BaseException) -> str | None:
    """Google's own sentence about a request it refused, without the project and the account; None for any other error."""
    text = str(exc)
    body = None if "openrouter" in f"{getattr(exc, 'llm_provider', '')} {text}".lower() else _GOOGLE_ERROR.search(text)
    if body is None:
        return None
    try:
        words = json.loads(f'"{body[2]}"', strict=False)
    except ValueError:  # quoted once more on its way here
        words = re.sub(r"\\(.)", lambda m: " " if m[1] in "nrt" else m[1], body[2])
    words = " ".join(redact_secrets(words).split())
    if settings.VERTEXAI_PROJECT:
        words = re.sub(rf"(?<![\w-]){re.escape(settings.VERTEXAI_PROJECT)}(?![\w-])", _HIDDEN, words)
    for identity, shown in _IDENTITIES:
        words = identity.sub(shown, words)
    return f"The model provider refused this request (HTTP {body[1]}): {words[:600]}"


def _duration(seconds: float) -> str:
    whole = int(round(seconds))
    return f"{whole // 60} min {whole % 60} s" if whole >= 60 else f"{whole} s"


def _join_seconds(values: tuple[float, ...]) -> str:
    parts = [f"{v:g} s" for v in values]
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def friendly_provider_error(exc: BaseException) -> str | None:
    """Say plainly that the model provider did not answer, or why it refused, else None.

    Covers the failures a call ends on after its retries (W5): a timeout, a
    503 or a 500, and any 5xx of OpenRouter (LiteLLM's APIError). Rate limits
    are already explained by friendly_setup_error.
    APIConnectionError is deliberately NOT covered: LiteLLM also uses it as the
    catch-all for errors it cannot map, and a wrong diagnosis is worse than a
    raw one (see the module docstring). A local Ollama model (llm_provider
    starting with "ollama") gets its own sentence for any of the three,
    because the server is the user's own machine, not a cloud provider;
    every other provider gets the "did not answer" sentence. Any other answer
    of Google's is shown in its own words (_provider_words).
    """
    if isinstance(exc, litellm.Timeout):
        what = "gave no reply"
    elif isinstance(exc, litellm.ServiceUnavailableError):
        what = "reported itself unavailable (HTTP 503)"
    elif isinstance(exc, litellm.InternalServerError):
        what = "failed with a server error (HTTP 500)"
    elif (_openrouter_status(exc) or 0) >= 500:
        what = f"failed with a server error (HTTP {exc.status_code})"
    else:
        return _provider_words(exc)
    report = report_of(exc)
    if report is None:
        model = "/".join(p for p in (getattr(exc, "llm_provider", ""), getattr(exc, "model", "")) if p)
        detail = f"{model or 'The model'} {what}."
    else:
        detail = f"{report.model} {what} after {report.tries} tries over {_duration(report.elapsed_s)}"
        if report.timed_out_after_s:
            if len(report.timed_out_after_s) == 1:
                detail += f" (the try that timed out had a limit of {_join_seconds(report.timed_out_after_s)})"
            else:
                detail += f" (the tries that timed out had limits of {_join_seconds(report.timed_out_after_s)})"
        detail += "."
    if str(getattr(exc, "llm_provider", "") or "").startswith("ollama"):
        return redact_secrets(
            f"Your local model did not answer. {detail} This comes from your own Ollama "
            "server, not from your test description — check that Ollama is running at "
            "the OLLAMA_API_BASE address and that the model is pulled; a large model on "
            "a CPU can need longer than the 600 s LiteLLM allows per request by default."
        )
    return redact_secrets(
        f"The model provider did not answer. {detail} The problem is on the provider's "
        "side, not in your test description — try again in a few minutes."
    )
