"""MODEL_PROVIDER=openrouter (plan v3, s1222-2): routing, the key, schema enforcement, and what reaches the wire.

Every assertion on a request reads the HTTP body LiteLLM 1.105.3 built for OpenRouter (HTTPHandler.post is
replaced: it records the body and answers itself), never our own kwarg names (CLAUDE.md: assert on the wire).
SETTINGS holds the plan's arms at their lowest thinking level, as OPENROUTER_MODEL_SETTINGS carries them; UP holds
arm E (DeepSeek at low) and the other arms' next level (arm.sh --up).
No provider call is made.

Referenced by: nothing (test module).
Depends on: src/backend/crew_ai/llm_provider_routing.py, src/backend/crew_ai/cleaned_llm_wrapper.py,
            src/backend/crew_ai/model_map_fallback.py, src/backend/crew_ai/pinned_model_entries.json,
            src/backend/crew_ai/optimization/learning_config.py, src/backend/core/config.py, litellm 1.105.3.
"""

import contextlib
import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import litellm
import pytest
from pydantic import BaseModel, ValidationError
from litellm.llms.custom_httpx.http_handler import HTTPHandler
from litellm.utils import supports_response_schema, type_to_response_format_param

from src.backend.crew_ai import model_map_fallback as fallback
from src.backend.crew_ai.tasks import AssemblyOutput, PlannedStep, PlanOutput

D = "deepseek/deepseek-v4.1-flash-1214"
Q = "qwen/qwen3.8-flash"
R = "qwen/qwen4-35b-a3b"
L = "google/gemini-3.5-flash-lite"
M = "meta/muse-ember-1.1"
H = "anthropic/claude-haiku-5.5"
ARMS = [D, Q, R, L, M, H]
# input, output, cached input: the first host of the plan's table, read 2026-12-22
PRICES = {D: (1.5e-07, 6e-07, 3e-09), Q: (1.5e-07, 4.7e-07, 1.6e-08), R: (6e-08, 3.6e-07, 3e-09),
          L: (3e-07, 2.5e-06, 3e-08), M: (7e-08, 3.5e-07, 2e-09), H: (1e-07, 5e-07, 1e-08)}
MESSAGES = [{"role": "user", "content": "x"}]
REQUIRE = {"require_parameters": True}
CREW_STOP = ["\nObservation:"]


def _arm(reasoning, hosts, omit=(), point_unit="grid"):
    return {"body": {"reasoning": reasoning, "provider": {**REQUIRE, "only": hosts}},
            "omit": list(omit), "point_unit": point_unit}


SETTINGS = {
    D: _arm({"effort": "none"}, ["parasail/fp8", "coreweave/fp8"]),
    Q: _arm({"enabled": False}, ["alibaba"]),
    R: _arm({"effort": "none"}, ["alibaba", "coreweave/bf16"]),
    L: _arm({"effort": "minimal"}, ["google-ai-studio"], omit=["stop"]),
    M: _arm({"effort": "minimal"}, ["meta"], omit=["stop"]),
    H: _arm({"effort": "none"}, ["anthropic"], omit=["temperature"], point_unit="pixel"),
}



def _up(model, reasoning):
    return {**SETTINGS[model], "body": {**SETTINGS[model]["body"], "reasoning": reasoning}}


UP = {
    "E": (D, _up(D, {"effort": "low"})),
    "Q-up": (Q, _up(Q, {"enabled": True, "max_tokens": 1024})),
    "R-up": (R, _up(R, {"effort": "low"})),
    "L-up": (L, _up(L, {"effort": "low"})),
    "M-up": (M, _up(M, {"effort": "low"})),
    "H-up": (H, _up(H, {"effort": "low"})),
}
WIRE = [*SETTINGS.items(), *UP.values()]


def _env(model_settings=None):
    """The process environment a run gets; no settings = the variable set but empty."""
    value = "" if model_settings is None else json.dumps(model_settings)
    return patch.dict(os.environ, {"OPENROUTER_API_KEY": "or-key", "OPENROUTER_MODEL_SETTINGS": value})


def _settings():
    s = MagicMock()
    s.LLM_EMPTY_RESPONSE_MAX_RETRIES = 2
    s.LLM_REQUEST_TIMEOUT_S = 60
    return patch("src.backend.core.config.settings", s)


@pytest.fixture
def fresh_map():
    """litellm.model_cost without our pins (another test's get_llm may have left them), restored afterwards."""
    with patch.dict(litellm.model_cost), patch.object(fallback, "_checked", set()):
        for model in ARMS:
            litellm.model_cost.pop(f"openrouter/{model}", None)
        litellm.utils._invalidate_model_cost_lowercase_map()
        yield
    litellm.utils._invalidate_model_cost_lowercase_map()


def _llm(model, response_format=None, model_settings=None):
    from src.backend.crew_ai.cleaned_llm_wrapper import get_llm
    with _settings(), _env(model_settings):
        return get_llm("openrouter", model, response_format=response_format)


@contextlib.contextmanager
def _openrouter(status=200, content="ok"):
    """OpenRouter's HTTP layer replaced: yields the list of recorded requests; nothing leaves the process."""
    seen = []
    reply = {"id": "1", "object": "chat.completion", "created": 1, "model": "m",
             "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
             "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2, "cost": 0.5}}

    def post(self, url, *args, **kw):
        seen.append({"url": url, "headers": kw["headers"], "body": json.loads(kw["data"])})
        request = httpx.Request("POST", url)
        if status != 200:
            error = httpx.Response(status, json={"error": {"code": status, "message": "no"}}, request=request)
            raise httpx.HTTPStatusError("no", request=request, response=error)
        return httpx.Response(200, json=reply, request=request)

    with patch.object(HTTPHandler, "post", post):
        yield seen


def _llm_wire(llm) -> dict:
    """The one body a real llm.call sends (crewai's LLM.call, then litellm.completion)."""
    with _settings(), _openrouter() as seen:
        assert llm.call(MESSAGES) == "ok"
    assert [r["url"] for r in seen] == ["https://openrouter.ai/api/v1/chat/completions"]
    assert seen[0]["headers"]["Authorization"] == "Bearer or-key"
    return seen[0]["body"]


class TestRouting:
    @pytest.mark.parametrize("model", ARMS)
    def test_the_slash_in_the_id_is_kept(self, model):
        from src.backend.crew_ai.llm_provider_routing import resolve_model_string
        assert resolve_model_string("openrouter", model) == f"openrouter/{model}"

    def test_google_is_not_stripped(self):
        from src.backend.crew_ai.llm_provider_routing import resolve_model_string
        assert resolve_model_string("openrouter", L) == "openrouter/google/gemini-3.5-flash-lite"

    def test_a_stale_openrouter_prefix_is_stripped(self):
        from src.backend.crew_ai.llm_provider_routing import resolve_model_string
        assert resolve_model_string("openrouter", f"openrouter/{Q}") == f"openrouter/{Q}"


class TestGetLlm:
    def test_the_key_comes_from_openrouter_api_key_never_gemini(self, fresh_map):
        from src.backend.crew_ai.cleaned_llm_wrapper import get_llm
        with _settings(), patch.dict(os.environ, {"OPENROUTER_API_KEY": "or-key", "GEMINI_API_KEY": "gm-key"}):
            llm = get_llm("openrouter", Q)
        assert llm.model == f"openrouter/{Q}"
        assert llm.api_key == "or-key"

    def test_the_cloud_retry_policy_applies(self, fresh_map):
        from src.backend.crew_ai.provider_retry import ProviderRetryPolicy
        llm = _llm(L)
        assert llm._provider_retry == ProviderRetryPolicy(60)
        assert llm.additional_params["num_retries"] == 0

    @pytest.mark.parametrize("status, tries", [
        (429, 5), (502, 5), (503, 5),  # a rejection: our wrapper's 4 retries
        (400, 1), (401, 1), (402, 1), (404, 1),  # 402 = no credit left, 404 = no host honours the parameters
    ])
    def test_which_openrouter_errors_are_retried(self, fresh_map, status, tries):
        llm = _llm(Q)
        with _settings(), _openrouter(status) as seen, pytest.raises(Exception), \
                patch("src.backend.crew_ai.cleaned_llm_wrapper.time.sleep"):
            llm.call(MESSAGES)
        assert len(seen) == tries

    @pytest.mark.parametrize("model", ARMS)
    @pytest.mark.parametrize("schema", [PlanOutput, AssemblyOutput], ids=["plan", "assembly"])
    def test_the_schema_is_kept_for_every_arm(self, fresh_map, model, schema):
        """Without our pinned entry LiteLLM knows none of these ids and get_llm drops response_format."""
        assert _llm(model, schema).response_format is schema


class TestTheWire:
    @pytest.mark.parametrize("model, setting", WIRE, ids=[*ARMS, *UP])
    def test_the_whole_body(self, fresh_map, model, setting):
        """Nothing else goes out: with require_parameters an extra parameter can leave no host."""
        assert _llm_wire(_llm(model, PlanOutput, setting)) == {
            "model": model,
            "messages": MESSAGES,
            "stream": False,
            "response_format": type_to_response_format_param(PlanOutput),
            "usage": {"include": True},
            **setting["body"],
        }

    def test_without_settings_only_require_parameters_is_added(self, fresh_map):
        body = _llm_wire(_llm(D))
        assert body == {"model": D, "messages": MESSAGES, "stream": False, "usage": {"include": True},
                        "provider": REQUIRE}

    @pytest.mark.parametrize("omit", [[], ["stop"]], ids=["sent", "omitted"])
    def test_stop_on_a_real_crew_run(self, fresh_map, omit):
        """crewai adds its own `stop` to the agent's call; no Muse host and no flash-lite host (beside temperature) takes it."""
        from crewai import Agent, Crew, Task

        class Reply(BaseModel):
            code: str

        llm = _llm(L, Reply, {**SETTINGS[L], "omit": omit})
        agent = Agent(role="Tester", goal="Reply with JSON.", backstory="You reply with JSON.",
                      llm=llm, verbose=False, allow_delegation=False)
        task = Task(description="Reply with a code key.", expected_output="JSON with a code key.",
                    agent=agent, output_pydantic=Reply)
        with _settings(), _openrouter(content='{"code": "x"}') as seen:
            Crew(agents=[agent], tasks=[task], verbose=False).kickoff()
        assert [r["body"].get("stop", "absent") for r in seen] == ["absent" if omit else CREW_STOP]
        assert seen[0]["body"]["provider"] == SETTINGS[L]["body"]["provider"]
        assert seen[0]["body"]["reasoning"] == {"effort": "minimal"}

    @pytest.mark.parametrize("model", [L, Q])
    @pytest.mark.parametrize("schema", [PlanOutput, AssemblyOutput], ids=["plan", "assembly"])
    def test_the_body_carries_the_strict_schema(self, fresh_map, model, schema):
        """OpenAI-style strict json_schema: every field required, nullable, no defaults."""
        body = _llm_wire(_llm(model, schema))
        assert body["response_format"] == type_to_response_format_param(schema)
        assert body["response_format"]["json_schema"]["strict"] is True

    def test_the_plan_step_requires_every_field(self, fresh_map):
        schema = _llm_wire(_llm(Q, PlanOutput))["response_format"]["json_schema"]["schema"]
        step = schema["$defs"]["PlannedStep"]
        assert sorted(step["required"]) == sorted(PlannedStep.model_fields)
        assert '"default"' not in json.dumps(schema)

    @pytest.mark.parametrize("model", [D, H])
    def test_the_conflict_detection_path_sends_the_same_settings(self, fresh_map, model):
        """learning_config calls litellm.completion directly, with temperature 0: one rule, both call sites."""
        from src.backend.core import config as config_module
        from src.backend.crew_ai.optimization.learning_config import (
            _call_conflict_detection_llm,
            _get_conflict_detection_completion_kwargs,
            _get_conflict_detection_model,
        )
        with patch.object(config_module.settings, "MODEL_PROVIDER", "openrouter"), \
                patch.object(config_module.settings, "ONLINE_MODEL", model), \
                _env(SETTINGS[model]), _openrouter(400) as seen, pytest.raises(litellm.BadRequestError):
            _call_conflict_detection_llm(_get_conflict_detection_model(), MESSAGES,
                                         _get_conflict_detection_completion_kwargs())
        body = seen[0]["body"]
        assert body["model"] == model
        assert {k: body[k] for k in SETTINGS[model]["body"]} == SETTINGS[model]["body"]
        assert body.get("temperature", "absent") == ("absent" if model == H else 0)


class TestModelSettings:
    @pytest.mark.parametrize("raw", ["", "  ", "{}", '{"body": {}}', '{"body": {"provider": {}}}'])
    def test_the_defaults(self, raw):
        from src.backend.crew_ai.llm_provider_routing import parse_openrouter_model_settings
        assert parse_openrouter_model_settings(raw) == {"body": {"provider": REQUIRE}, "omit": [], "point_unit": "grid"}

    @pytest.mark.parametrize("model", ARMS)
    def test_a_full_value_is_kept_as_it_is(self, model):
        from src.backend.crew_ai.llm_provider_routing import parse_openrouter_model_settings
        assert parse_openrouter_model_settings(json.dumps(SETTINGS[model])) == SETTINGS[model]

    @pytest.mark.parametrize("raw, said", [
        ("{body", "not valid JSON"),
        ("[]", "JSON object"),
        ('{"boddy": {}}', "unknown key"),
        ('{"body": []}', "body"),
        ('{"body": {"provider": "alibaba"}}', "provider"),
        ('{"body": {"provider": {"require_parameters": false}}}', "require_parameters"),
        ('{"omit": "stop"}', "omit"),
        ('{"omit": [1]}', "omit"),
        ('{"omit": null}', "omit"),
        ('{"omit": ["usage"]}', "usage"),  # LiteLLM always writes it: the omit could not be kept
        ('{"omit": ["reasoning"], "body": {"reasoning": {"effort": "low"}}}', "reasoning"),
        ('{"point_unit": "percent"}', "point_unit"),
        ('{"point_unit": ["grid"]}', "point_unit"),
    ])
    def test_startup_refuses_a_bad_value(self, raw, said):
        """Settings() runs when config is imported, so the process never starts serving."""
        from src.backend.core.config import Settings
        with patch.dict(os.environ, {"OPENROUTER_MODEL_SETTINGS": raw}), pytest.raises(ValidationError) as refused:
            Settings()
        message = refused.value.errors()[0]["msg"]
        assert "OPENROUTER_MODEL_SETTINGS" in message
        assert said in message

    def test_startup_accepts_a_good_value(self):
        from src.backend.core.config import Settings
        with _env(SETTINGS[H]):
            assert json.loads(Settings().OPENROUTER_MODEL_SETTINGS) == SETTINGS[H]


class TestPinnedEntries:
    @pytest.mark.parametrize("model", ARMS)
    def test_each_arm_is_schema_and_vision_capable_after_the_check(self, fresh_map, model):
        routed = f"openrouter/{model}"
        # LiteLLM 1.105.3 lists no openrouter/ id: a gemini- or claude-named one reads schema-True (by name), the rest
        # schema-False, so get_llm would drop response_format for them
        assert not fallback._known(routed)
        assert supports_response_schema(model=routed) is (model in (L, H))
        fallback.ensure_model_entry("openrouter", routed)
        assert supports_response_schema(model=routed, custom_llm_provider="openrouter") is True
        assert litellm.supports_vision(model=routed) is True

    @pytest.mark.parametrize("model", ARMS)
    def test_the_first_hosts_prices_are_pinned(self, fresh_map, model):
        routed = f"openrouter/{model}"
        fallback.ensure_model_entry("openrouter", routed)
        info = litellm.get_model_info(model=routed)
        assert (info["input_cost_per_token"], info["output_cost_per_token"],
                info["cache_read_input_token_cost"]) == PRICES[model]
        assert info["supports_reasoning"] is True

    @pytest.mark.parametrize("model", ARMS)
    def test_no_arm_logs_a_warning(self, fresh_map, caplog, model):
        """LiteLLM never lists these ids: using the pin is the normal state, not a failed download."""
        with caplog.at_level("WARNING", logger=fallback.__name__):
            fallback.ensure_model_entry("openrouter", f"openrouter/{model}")
        assert caplog.records == []

    def test_the_pin_survives_the_live_price_list_swap(self, fresh_map):
        """price_list adopts the live list (replacing model_cost wholesale), then forgets and re-checks."""
        import asyncio

        from litellm.litellm_core_utils import get_model_cost_map as cost_map

        from src.backend.core import price_list
        from src.backend.core.config import settings

        routed = f"openrouter/{D}"
        fallback.ensure_model_entry("openrouter", routed)
        live = {k: v for k, v in litellm.model_cost.items() if not k.startswith("openrouter/")}
        with patch.object(litellm, "model_cost", dict(litellm.model_cost)), \
                patch.object(cost_map, "refetch_model_cost_map",
                             AsyncMock(return_value=cost_map.ModelCostMapReloaded(model_cost_map=live))), \
                patch.object(settings, "MODEL_PROVIDER", "openrouter"), \
                patch.object(settings, "ONLINE_MODEL", D):
            asyncio.run(price_list.load_live_price_list())
            assert routed in litellm.model_cost
            assert supports_response_schema(model=routed) is True
            assert litellm.get_model_info(model=routed)["input_cost_per_token"] == PRICES[D][0]
