"""A misconfigured provider must produce an instruction, not a JSON dump.

Every string below was captured from a real litellm failure (2026-08-17) rather
than invented, so the matching cannot drift away from what the SDK actually
raises. Before this mapping existed, an invalid API key — the single most common
first-run mistake — rendered ~15 lines of google.rpc.ErrorInfo in the UI with no
mention of which setting was wrong or where to fix it.
"""
import json
from types import SimpleNamespace

import litellm
import pytest
from crewai.utilities.agent_utils import is_context_length_exceeded

from src.backend.core import provider_errors
from src.backend.core.provider_errors import friendly_setup_error, friendly_provider_error
from src.backend.crew_ai.provider_retry import RetryReport, attach_report, cut_answer_error
from src.backend.crew_ai.tasks import assembly_output_guardrail

# --- verbatim captures -------------------------------------------------------

AI_STUDIO_BAD_KEY = (
    'litellm.AuthenticationError: geminiException - {   "error": {     "code": 400,'
    '     "message": "API key not valid. Please pass a valid API key.",'
    '     "status": "INVALID_ARGUMENT",     "details": [       {'
    '         "@type": "type.googleapis.com/google.rpc.ErrorInfo",'
    '         "reason": "API_KEY_INVALID",         "domain": "googleapis.com",'
    '         "metadata": {           "service": "generativelanguage.googleapis.com" } } ] } }'
)

VERTEX_MISSING_CREDENTIALS = (
    "litellm.APIConnectionError: Unable to load vertex credentials from environment. "
    "Got=/app/credentials.json Traceback (most recent call last): ..."
)

VERTEX_BILLING_DISABLED = (
    'litellm.BadRequestError: VertexAIException BadRequestError - {   "error": {'
    '     "code": 403,     "message": "This API method requires billing to be enabled.'
    ' Please enable billing on project #proj-123 by visiting'
    ' https://console.developers.google.com/billing/enable?project=proj-123 then retry.",'
    '     "status": "PERMISSION_DENIED" } }'
)


class TestRecognisedMisconfigurations:
    def test_invalid_ai_studio_key_names_the_setting_and_the_file(self):
        msg = friendly_setup_error(Exception(AI_STUDIO_BAD_KEY))
        assert msg is not None
        assert "GEMINI_API_KEY" in msg
        assert "src/backend/.env" in msg
        assert "aistudio.google.com" in msg
        # The raw SDK noise must not be forwarded to the user.
        assert "google.rpc.ErrorInfo" not in msg
        assert "INVALID_ARGUMENT" not in msg

    def test_missing_vertex_credentials_points_at_the_key_file(self):
        msg = friendly_setup_error(Exception(VERTEX_MISSING_CREDENTIALS))
        assert msg is not None
        assert "credentials.json" in msg
        # The compose overlay is exactly what a user forgets to pass.
        assert "docker-compose.vertex.yml" in msg

    def test_billing_disabled_is_explained_not_dumped(self):
        msg = friendly_setup_error(Exception(VERTEX_BILLING_DISABLED))
        assert msg is not None
        assert "billing" in msg.lower()
        assert "PERMISSION_DENIED" not in msg

    def test_vertex_api_not_enabled(self):
        raw = (
            'VertexAIException - {"error": {"code": 403, "message": '
            '"Vertex AI API has not been used in project 12345 before or it is disabled.", '
            '"status": "PERMISSION_DENIED", "details": [{"reason": "SERVICE_DISABLED"}]}}'
        )
        msg = friendly_setup_error(Exception(raw))
        assert msg is not None
        assert "aiplatform.googleapis.com" in msg or "Vertex AI API" in msg

    def test_rate_limit_is_explained(self):
        raw = "litellm.RateLimitError: VertexAIException - 429 Resource exhausted, quota exceeded"
        msg = friendly_setup_error(Exception(raw))
        assert msg is not None
        assert "rate" in msg.lower() or "quota" in msg.lower()


class TestDoesNotMisdiagnose:
    """A wrong instruction is worse than a raw error — it sends the user to fix
    something that was never broken. These are all shapes that a substring match
    on '429' or 'permission denied' would have mislabelled."""

    @pytest.mark.parametrize("raw", [
        "Workflow 429abc-def failed to assemble code",
        "completion_tokens=4290 exceeded budget",
        "Run id 8996de27-429f-4b92 produced no output.xml",
    ])
    def test_a_bare_429_substring_is_not_a_rate_limit(self, raw):
        assert friendly_setup_error(Exception(raw)) is None

    @pytest.mark.parametrize("raw", [
        "PermissionError: [Errno 13] Permission denied: '/app/robot_tests/run-1'",
        "docker: permission denied while trying to connect to the Docker daemon socket",
    ])
    def test_filesystem_permission_errors_are_not_vertex_iam(self, raw):
        # A Linux bind-mount ownership problem is common and has nothing to do
        # with roles/aiplatform.user.
        assert friendly_setup_error(Exception(raw)) is None

    def test_a_real_rate_limit_is_still_caught(self):
        for raw in ("litellm.RateLimitError: 429 Resource exhausted",
                    'VertexAIException - {"code": 429, "status": "RESOURCE_EXHAUSTED"}'):
            msg = friendly_setup_error(Exception(raw))
            assert msg is not None, raw
            assert "rate" in msg.lower() or "quota" in msg.lower()


def _google(code, message, status, exc=litellm.BadRequestError):
    body = f'{{\n  "error": {{\n    "code": {code},\n    "message": "{message}",\n    "status": "{status}"\n  }}\n}}\n'
    return exc(message=f"Vertex_aiException BadRequestError - {body}", model="gemini-3.8-flash", llm_provider="vertex_ai")


class TestGooglesOwnWords:
    """An answer without a sentence of ours is shown as Google wrote it, without the project and the account."""

    # the first is the answer of 2026-12-28, with another project number
    @pytest.mark.parametrize(("message", "shown"), [
        ("Spend cap breached for project: projects/1000000000001 for service: aiplatform.googleapis.com. Correlation id: -292692078987162845",
         "Spend cap breached for project: [hidden] for service: aiplatform.googleapis.com. Correlation id: [hidden]"),
        ("Permission 'aiplatform.endpoints.predict' denied on resource '//aiplatform.googleapis.com/projects/my-shop/locations/global/x' (or it may not exist).",
         "Permission 'aiplatform.endpoints.predict' denied on resource '//aiplatform.googleapis.com/[hidden]/locations/global/x' (or it may not exist)."),
        ("Account robot@my-shop.iam.gserviceaccount.com of project #my-shop-12 is off, see https://console.cloud.google.com/iam?project=my-shop-12 now",
         "Account [hidden] of project #[hidden] is off, see https://console.cloud.google.com/iam now"),
        ("The project my-shop-12 is closed. If this project was closed recently, wait.",
         "The project [hidden] is closed. If this project was closed recently, wait."),
        (r"The value \"high\" is\nnot allowed", 'The value "high" is not allowed'),
        (r"The value \u201chigh\u201d is not allowed", "The value \u201chigh\u201d is not allowed"),
        (r"The model\'s value is\nnot allowed", "The model's value is not allowed"),  # no JSON escape
        ("Permission denied on resource project otherproject.", "Permission denied on resource project [hidden]."),
        ("Permission denied on resource project example.com:my-shop.", "Permission denied on resource project [hidden]."),
        (r"Permission denied on resource project \u0027otherproject\u0027.", "Permission denied on resource project '[hidden]'."),
        ("The resource project is not found.", "The resource project is not found."),
    ])
    def test_the_words_without_the_names(self, message, shown):
        exc = _google(403, message, "PERMISSION_DENIED")
        assert friendly_setup_error(exc, "vertex") is None
        assert friendly_provider_error(exc) == f"The model provider refused this request (HTTP 403): {shown}"

    @pytest.mark.parametrize(("message", "shown"), [
        ("The originating IP address of the call (203.0.113.57) violates this restriction.", "The originating IP address of the call ([hidden]) violates this restriction."),
        ("The call from 2401:4900:1c2a:77f1::1 is refused.", "The call from [hidden] is refused."),
        ("The call from 2600::1234 is refused.", "The call from [hidden] is refused."),
        ("The billing account 01A2B3-4C5D6E-F7A8B9 is not open.", "The billing account [hidden] is not open."),
        ("Permission denied on resource project myshop.", "Permission denied on resource project [hidden]."),
        ("Access to `myshop` was denied.", "Access to `[hidden]` was denied."),
        # what helps the user stays
        ("The input token count (1250000) exceeds the maximum number of tokens allowed (1048576).", None),
        ("models/gemini-3.8-flash is not found for API version v1beta at 10:18:49.", None),
        ("Your project has been denied access. Please contact support.", None),
    ])
    def test_addresses_and_our_own_project_are_hidden_and_limits_are_not(self, message, shown, monkeypatch):
        monkeypatch.setattr(provider_errors.settings, "VERTEXAI_PROJECT", "myshop")
        said = friendly_provider_error(_google(400, message, "INVALID_ARGUMENT"))
        assert said == f"The model provider refused this request (HTTP 400): {shown or message}"

    def test_a_key_in_the_words_is_masked(self):
        assert "AIzaSy" not in friendly_provider_error(_google(400, "bad call ?key=AIzaSy" + "C" * 33, "INVALID_ARGUMENT"))

    def test_a_long_key_block_is_masked_whole(self):
        block = "-----BEGIN PRIVATE KEY-----" + "Qk1F" * 600 + "-----END PRIVATE KEY-----"
        assert "Qk1F" not in friendly_provider_error(_google(400, f"bad value {block}", "INVALID_ARGUMENT"))

    def test_known_answers_keep_their_sentence(self):
        assert friendly_setup_error(Exception(VERTEX_BILLING_DISABLED)).startswith("This Google Cloud project needs billing")
        gone = _google(503, "The service is currently unavailable.", "UNAVAILABLE", litellm.ServiceUnavailableError)
        assert friendly_provider_error(gone).startswith("The model provider did not answer.")

    def test_a_host_behind_openrouter_is_not_quoted(self):
        exc = _google(403, "Spend cap breached for project: projects/other-company", "PERMISSION_DENIED")
        exc.llm_provider = "openrouter"
        assert friendly_provider_error(exc) is None


class TestPassthrough:
    @pytest.mark.parametrize("raw", [
        "Failed to generate valid Robot Framework code: unexpected token",
        "runner-exec unreachable: Read timed out",
        "",
    ])
    def test_unrecognised_errors_return_none(self, raw):
        # Not every failure is a setup problem. Anything unrecognised must fall
        # through to the existing message rather than be mislabelled.
        assert friendly_setup_error(Exception(raw)) is None

    def test_secrets_never_survive_into_a_friendly_message(self):
        leaky = (
            "API key not valid. Please pass a valid API key. reason: API_KEY_INVALID "
            "url ...generateContent?key=AIzaSy" + "C" * 33
        )
        msg = friendly_setup_error(Exception(leaky))
        assert msg is not None
        assert "AIzaSy" not in msg


class TestACutAnswer:
    """The length limit (cut_answer_error) and a JSON that never closes (the assembler's guardrail) read the same."""

    @pytest.mark.parametrize("exc", [
        cut_answer_error("vertex_ai/gemini-3.8-flash"),
        Exception("Task failed guardrail validation after 1 retries. Last error: "
                  + assembly_output_guardrail(SimpleNamespace(raw='{"code": "*** Settings ***'))[1]),
    ], ids=["the length limit", "a JSON that never closes"])
    @pytest.mark.parametrize("provider", ["vertex", "gemini", "local", "openrouter", None])
    def test_one_plain_sentence_with_something_to_do(self, exc, provider):
        msg = friendly_setup_error(exc, provider)
        assert msg.startswith("The AI model stopped in the middle of its answer")
        assert "Try again" in msg and "another model in src/backend/.env" in msg
        assert "no content" not in msg and "empty" not in msg and "litellm" not in msg

    def test_crewai_does_not_take_it_for_a_full_context_window(self):
        # agent_executor.py summarises the conversation and asks again when is_context_length_exceeded says so.
        assert not is_context_length_exceeded(cut_answer_error("vertex_ai/gemini-3.8-flash"))


class TestGoogleAiStudioDailyQuota:
    def _429(self, quota_id):
        """A Google AI Studio 429 as litellm 1.75.3 wraps it (body shape: inspect_ai#5526)."""
        body = {"error": {
            "code": 429,
            "message": "You exceeded your current quota, please check your plan and billing details.",
            "status": "RESOURCE_EXHAUSTED",
            "details": [
                {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                 "violations": [{"quotaId": quota_id}]},
                {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "34s"},
            ],
        }}
        return litellm.RateLimitError(message="VertexAIException - " + json.dumps(body, indent=2),
                                      llm_provider="gemini", model="gemini-3.5-flash")

    def test_per_day_quota_says_when_it_resets(self):
        msg = friendly_setup_error(self._429("GenerateRequestsPerDayPerProjectPerModel-FreeTier"))
        assert "daily quota for this model is used up" in msg
        assert "midnight Pacific time" in msg

    def test_per_minute_quota_keeps_the_rate_limit_message(self):
        msg = friendly_setup_error(self._429("GenerateRequestsPerMinutePerProjectPerModel-FreeTier"))
        assert msg.startswith("The model provider rate-limited this request")

    def test_per_day_quota_is_provider_neutral_for_vertex(self):
        exc = self._429("GenerateRequestsPerDayPerProjectPerModel-FreeTier")
        exc.llm_provider = "vertex_ai"
        msg = friendly_setup_error(exc)
        assert "switch MODEL_PROVIDER to vertex" not in msg
        assert "(Google AI Studio free tier)" not in msg
        assert "retrying now will not help" in msg
        assert "midnight Pacific time" in msg


class TestProviderDidNotAnswer:
    def _timeout(self, report=True):
        exc = litellm.Timeout(message="litellm.Timeout: Connection timed out after None seconds.",
                              model="gemini-3.5-flash", llm_provider="vertex_ai")
        if report:
            attach_report(exc, RetryReport("vertex_ai/gemini-3.5-flash", 3, 3, 0,
                                           (60.0, 120.0, 240.0), 420.4, "Timeout"))
        return exc

    def test_timeout_after_all_tries_names_the_provider_and_the_waits(self):
        msg = friendly_provider_error(self._timeout())
        assert msg.startswith("The model provider did not answer.")
        assert "vertex_ai/gemini-3.5-flash" in msg
        assert "3 tries over 7 min 0 s" in msg
        assert "60 s, 120 s and 240 s" in msg
        assert "Connection timed out after None seconds" not in msg
        assert "waited" not in msg

    def test_timeout_wording_reports_limits_not_waits_plural(self):
        msg = friendly_provider_error(self._timeout())
        assert "the tries that timed out had limits of 60 s, 120 s and 240 s" in msg
        assert "waited" not in msg

    def test_timeout_wording_reports_limit_not_wait_singular(self):
        exc = litellm.Timeout(message="litellm.Timeout: Connection timed out after None seconds.",
                              model="gemini-3.5-flash", llm_provider="vertex_ai")
        attach_report(exc, RetryReport("vertex_ai/gemini-3.5-flash", 3, 1, 2,
                                       (60.0,), 61.0, "Timeout"))
        msg = friendly_provider_error(exc)
        assert "the try that timed out had a limit of 60 s" in msg
        assert "waited" not in msg

    def test_unavailable_503_after_rejections(self):
        exc = litellm.ServiceUnavailableError(
            message='VertexAIException - {"error": {"code": 503, "status": "UNAVAILABLE"}}',
            llm_provider="vertex_ai", model="gemini-3.5-flash")
        attach_report(exc, RetryReport("vertex_ai/gemini-3.5-flash", 5, 0, 5, (), 16.2,
                                       "ServiceUnavailableError"))
        msg = friendly_provider_error(exc)
        assert msg.startswith("The model provider did not answer.")
        assert "unavailable (HTTP 503)" in msg
        assert "5 tries over 16 s" in msg
        assert '"code": 503' not in msg

    def test_without_a_report_it_still_says_so_without_numbers(self):
        msg = friendly_provider_error(self._timeout(report=False))
        assert msg.startswith("The model provider did not answer.")
        assert "tries" not in msg

    @pytest.mark.parametrize("exc", [
        litellm.RateLimitError(message="429", llm_provider="vertex_ai", model="m"),
        litellm.APIConnectionError(message="unmapped", llm_provider="vertex_ai", model="m"),
        litellm.BadRequestError(message="400", model="m", llm_provider="vertex_ai"),
        RuntimeError("boom"),
    ])
    def test_everything_else_is_left_to_the_other_rules(self, exc):
        assert friendly_provider_error(exc) is None

    def test_a_vertex_timeout_still_blames_the_provider(self):
        msg = friendly_provider_error(self._timeout())
        assert msg.startswith("The model provider did not answer.")

    def test_an_ollama_timeout_blames_the_local_machine_not_the_provider(self):
        exc = litellm.Timeout(message="litellm.Timeout: Connection timed out after None seconds.",
                              model="llama3", llm_provider="ollama")
        msg = friendly_provider_error(exc)
        assert msg.startswith("Your local model did not answer.")
        assert "ollama/llama3 gave no reply." in msg
        assert "provider's side" not in msg

    def test_an_ollama_chat_timeout_is_also_local(self):
        exc = litellm.Timeout(message="litellm.Timeout: Connection timed out after None seconds.",
                              model="llama3", llm_provider="ollama_chat")
        msg = friendly_provider_error(exc)
        assert msg.startswith("Your local model did not answer.")


OPENROUTER = {"llm_provider": "openrouter", "model": "meta/muse-ember-1.1"}


def _openrouter_error(status, text="Provider returned error"):
    """The class LiteLLM 1.105.3 gives an OpenRouter answer of this status (read 2026-12-25 from a local fake server)."""
    message = "OpenrouterException - " + json.dumps({"error": {"message": text, "code": status}, "user_id": "user_2abcDEF"})
    if status == 401:
        return litellm.AuthenticationError(message=message, **OPENROUTER)
    if status == 404:
        return litellm.NotFoundError(message=message, **OPENROUTER)
    if status == 503:
        return litellm.ServiceUnavailableError(message=message, **OPENROUTER)
    return litellm.APIError(status_code=status, message=message, **OPENROUTER)


class TestOpenRouterRefuses:
    @pytest.mark.parametrize("status, start, names", [
        (401, "OpenRouter rejected the API key (HTTP 401).", ["OPENROUTER_API_KEY"]),
        (402, "OpenRouter refused this request (HTTP 402):", ["OPENROUTER_API_KEY", "credit", "limit"]),
        (403, "OpenRouter refused this request (HTTP 403):", ["OPENROUTER_API_KEY", "limit", "this model", "check of the content"]),
        (404, "OpenRouter has no host that can serve this request (HTTP 404).",
         ["ONLINE_MODEL and OPENROUTER_MODEL,", "OPENROUTER_MODEL_SETTINGS"]),
    ])
    @pytest.mark.parametrize("text", [
        "Provider returned error",
        # A Google host's own words inside OpenRouter's answer: the status decides, never the text.
        "API key not valid API_KEY_INVALID", "PERMISSION_DENIED googleapis", "quota exceeded, RESOURCE_EXHAUSTED",
    ])
    def test_a_refusal_says_what_to_check(self, status, start, names, text):
        msg = friendly_setup_error(_openrouter_error(status, text), "openrouter")
        assert msg.startswith(start)
        assert ("not a fault in your test description" in msg) == (status != 403)  # a 403 can be about the content
        assert "hoever runs this Mark 1" in msg and "restart with: docker compose up -d" in msg
        assert all(name in msg for name in [*names, "src/backend/.env"])
        assert "user_2abc" not in msg and "litellm" not in msg and "[REDACTED]" not in msg

    @pytest.mark.parametrize("status", [401, 402, 403])
    def test_the_free_way_out_is_named_and_nobody_is_told_to_buy(self, status):
        msg = friendly_setup_error(_openrouter_error(status), "openrouter")
        assert "MODEL_PROVIDER=gemini" in msg and "free Google AI Studio key" in msg and "GEMINI_API_KEY" in msg
        assert not any(word in msg.lower() for word in ("buy", "add credit", "purchase", "top up"))

    @pytest.mark.parametrize("status", [500, 502, 503, 520])
    @pytest.mark.parametrize("text", ["Provider returned error", "RESOURCE_EXHAUSTED"])
    def test_a_server_error_is_the_provider_did_not_answer_sentence(self, status, text):
        exc = _openrouter_error(status, text)
        attach_report(exc, RetryReport("openrouter/meta/muse-ember-1.1", 5, 0, 5, (), 16.2, type(exc).__name__))
        assert friendly_setup_error(exc, "openrouter") is None
        msg = friendly_provider_error(exc)
        assert msg.startswith("The model provider did not answer. openrouter/meta/muse-ember-1.1 ")
        assert f"(HTTP {status}) after 5 tries over 16 s." in msg

    def test_the_runs_provider_is_enough(self):
        exc = litellm.APIError(status_code=402, message="no", llm_provider="", model="m")
        assert friendly_setup_error(exc, "openrouter").startswith("OpenRouter refused this request")

    def test_a_429_reads_as_before(self):
        exc = litellm.RateLimitError(message="OpenrouterException - Provider returned error", **OPENROUTER)
        assert friendly_setup_error(exc, "openrouter") == NEUTRAL_RATE_LIMITED

    @pytest.mark.parametrize("exc", [
        litellm.APIConnectionError(message="unmapped", **OPENROUTER),  # its status_code says 500
        litellm.BadRequestError(message="OpenrouterException - foo/bar is not a valid model ID", **OPENROUTER),
        litellm.BadRequestError(message="OpenrouterException - API key not valid", **OPENROUTER),   # a Google host's words
        litellm.BadRequestError(message="OpenrouterException - RESOURCE_EXHAUSTED", **OPENROUTER),
        litellm.APIError(status_code="server_error", message="a word where OpenRouter's code should be", **OPENROUTER),
        RuntimeError("HTTP 402 in some text"),
    ], ids=["connection", "400", "400 quoting a key error", "400 quoting a quota", "a word as the code", "not litellm's"])
    def test_everything_else_keeps_its_own_text(self, exc):
        assert friendly_setup_error(exc, "openrouter") is None
        assert friendly_provider_error(exc) is None

    def test_a_cut_answer_keeps_its_sentence(self):
        msg = friendly_setup_error(cut_answer_error("openrouter/meta/muse-ember-1.1"), "openrouter")
        assert msg.startswith("The AI model stopped in the middle of its answer")

    @pytest.mark.parametrize("provider", ["vertex", "gemini", "local", None])
    @pytest.mark.parametrize("status", [401, 402, 403, 404, 500, 502, 520])
    def test_other_providers_errors_get_no_openrouter_sentence(self, provider, status):
        exc = litellm.APIError(status_code=status, message="VertexAIException - x", llm_provider="vertex_ai", model="m")
        assert friendly_setup_error(exc, provider) is None
        assert friendly_provider_error(exc) is None


VERTEX_RATE_LIMITED = (
    "Vertex AI is out of capacity for this model right now (HTTP 429). Wait a minute and "
    "try again. If it keeps happening, set VERTEXAI_LOCATION in src/backend/.env to global "
    "unless your data must stay in one region (Google then routes requests to whichever "
    "region has capacity)."
)
AI_STUDIO_RATE_LIMITED = (
    "The model provider rate-limited this request (quota exceeded). Wait a moment and try "
    "again. If it keeps happening, the free tier is likely too small for back-to-back runs "
    "— switch MODEL_PROVIDER to vertex in src/backend/.env, or request more quota."
)
NEUTRAL_RATE_LIMITED = (
    "The model provider rate-limited this request (quota exceeded). Wait a moment and try again."
)


class TestRateLimitSentencePerProvider:
    """W5.1 Task 2b: the 429 sentence follows the run's own model_provider. It used to
    tell every user, Vertex users included, to switch MODEL_PROVIDER to vertex."""

    VERTEX_429 = "litellm.RateLimitError: VertexAIException - 429 Resource exhausted, quota exceeded"

    def _ai_studio_429(self, quota_id):
        body = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": [
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
             "violations": [{"quotaId": quota_id}]}]}}
        # LiteLLM labels a Google AI Studio error "vertex_ai" too: the label is no guide.
        return litellm.RateLimitError(message="VertexAIException - " + json.dumps(body),
                                      llm_provider="vertex_ai", model="gemini-3.5-flash")

    def test_vertex_is_never_told_to_switch_to_vertex(self):
        assert friendly_setup_error(Exception(self.VERTEX_429), provider="vertex") == VERTEX_RATE_LIMITED

    def test_gemini_per_minute_keeps_the_free_tier_advice(self):
        exc = self._ai_studio_429("GenerateRequestsPerMinutePerProjectPerModel-FreeTier")
        assert friendly_setup_error(exc, provider="gemini") == AI_STUDIO_RATE_LIMITED

    @pytest.mark.parametrize("provider", ["gemini", "vertex", "local", None])
    def test_a_per_day_quota_is_still_matched_first(self, provider):
        exc = self._ai_studio_429("GenerateRequestsPerDayPerProjectPerModel-FreeTier")
        msg = friendly_setup_error(exc, provider=provider)
        assert msg.startswith("The model provider's daily quota for this model is used up")

    @pytest.mark.parametrize("provider", ["local", None, "something-else"])
    def test_no_provider_advice_without_a_known_cloud_provider(self, provider):
        assert friendly_setup_error(Exception(self.VERTEX_429), provider=provider) == NEUTRAL_RATE_LIMITED

    def test_other_setup_sentences_do_not_depend_on_the_provider(self):
        for provider in ("vertex", "gemini", "local", None):
            msg = friendly_setup_error(Exception(AI_STUDIO_BAD_KEY), provider=provider)
            assert "GEMINI_API_KEY" in msg
