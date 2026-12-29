import json
import logging
from copy import deepcopy

import httpx
import litellm
import pytest
from litellm.types.utils import Choices, Message, ModelResponse, Usage
from openai.types.shared import Reasoning

from agents import Agent, RunConfig, Runner, function_tool
from agents.extensions.models.litellm_model import LitellmModel
from agents.model_settings import ModelSettings
from agents.models.interface import ModelTracing
from tests.model_test_helpers import get_response_obj, litellm_message_warnings
from tests.test_responses import get_function_tool, get_text_message

pytestmark = litellm_message_warnings


def test_falsy_reasoning_effort_is_preserved() -> None:
    class FalsyReasoning(Reasoning):
        def __bool__(self) -> bool:
            return False

    model = LitellmModel(model="test-model")
    settings = ModelSettings(reasoning=FalsyReasoning(effort="low"))

    assert model._get_reasoning_effort(settings) == "low"


# The real LiteLLM dispatcher imports Copilot authentication schemas even for OpenAI.
@pytest.mark.filterwarnings(
    r"ignore:Items? .+ on TypedDict class "
    r"'(_DeviceCode|_AccessTokenPoll|_CopilotUserPayload|_DeviceCodePayload|"
    r"_AccessTokenPollPayload|_GithubUserPayload|_CopilotEndpointsPayload)' "
    r"(is|are) using the `ReadOnly` qualifier\.:UserWarning:pydantic\._internal\._generate_schema$"
)
@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "force_responses", "settings", "expected_path", "expected_effort"),
    [
        ("handoff", False, None, "/v1/chat/completions", "none"),
        (None, False, None, "/v1/chat/completions", None),
        (None, False, ModelSettings(extra_args={"logprobs": False}), "/v1/chat/completions", None),
        (
            "handoff",
            False,
            ModelSettings(extra_args={"logprobs": False}),
            "/v1/chat/completions",
            "none",
        ),
        (None, True, ModelSettings(extra_args={"logprobs": False}), "/v1/responses", None),
        ("handoff", True, None, "/v1/responses", None),
        (
            "handoff",
            False,
            ModelSettings(extra_args={"reasoning_effort": "medium"}),
            "/v1/responses",
            "medium",
        ),
        (
            "handoff",
            False,
            ModelSettings(extra_args={"reasoning_summary": "auto"}),
            "/v1/chat/completions",
            "none",
        ),
        (
            "function",
            False,
            ModelSettings(extra_args={"extra_body": {"reasoningSummary": "auto", "store": True}}),
            "/v1/chat/completions",
            "none",
        ),
        (
            "function",
            True,
            ModelSettings(extra_args={"reasoning_summary": "auto"}),
            "/v1/responses",
            None,
        ),
        (
            "handoff",
            False,
            ModelSettings(
                extra_args={"reasoning_summary": "auto", "extra_body": {"reasoning_effort": "none"}}
            ),
            "/v1/responses",
            "none",
        ),
        (None, False, ModelSettings(temperature=0.2), "/v1/chat/completions", "none"),
        (
            None,
            False,
            ModelSettings(temperature=0.2, extra_args={"extra_body": {"reasoning_effort": "none"}}),
            "/v1/chat/completions",
            "none",
        ),
        (
            None,
            False,
            ModelSettings(
                extra_args={"extra_body": {"temperature": 0.2, "reasoning_effort": "high"}}
            ),
            "/v1/chat/completions",
            "high",
        ),
    ],
)
async def test_litellm_default_tool_effort_follows_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    tool: str | None,
    force_responses: bool,
    settings: ModelSettings | None,
    expected_path: str,
    expected_effort: str | None,
) -> None:
    from agents.extensions.models.litellm_provider import LitellmProvider

    monkeypatch.delenv("OPENAI_DEFAULT_MODEL", raising=False)
    monkeypatch.setattr(litellm, "api_base", "https://example.invalid/v1")
    monkeypatch.setattr(litellm, "route_all_chat_openai_to_responses", force_responses)
    requests: list[httpx.Request] = []

    # Inspect the HTTP request because the effort can change LiteLLM routing.
    async def capture(
        client: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/responses":
            payload = get_response_obj([get_text_message("ok")]).model_dump_json()
        else:
            choice = Choices(index=0, message=Message(role="assistant", content="ok"))
            payload = ModelResponse(model="gpt-6-luna", choices=[choice]).model_dump_json()
        return httpx.Response(
            200, request=request, content=payload, headers={"content-type": "application/json"}
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", capture)
    original = deepcopy(settings)
    result = await Runner.run(
        Agent(
            name="test",
            handoffs=[Agent(name="other")] if tool == "handoff" else [],
            tools=[get_function_tool()] if tool == "function" else [],
        ),
        "Hello",
        run_config=RunConfig(
            model_provider=LitellmProvider(), model_settings=settings, tracing_disabled=True
        ),
    )

    assert result.final_output == "ok"
    assert settings == original
    (request,) = requests
    body = json.loads(request.content)
    assert request.url.path == expected_path
    assert body["model"] == "gpt-6-luna"
    assert bool(body.get("tools")) is bool(tool)
    if settings is not None and settings.temperature is not None:
        assert body["temperature"] == settings.temperature
    assert "reasoning_summary" not in body
    assert "reasoningSummary" not in body
    extra_args = settings.extra_args if settings and settings.extra_args else {}
    if "logprobs" in extra_args and expected_path == "/v1/chat/completions":
        assert body["logprobs"] is extra_args["logprobs"]
    if "store" in extra_args.get("extra_body", {}):
        assert body["store"] is True
    if expected_path == "/v1/responses" and "reasoning_summary" in extra_args:
        assert body["reasoning"]["summary"] == "auto"
    else:
        assert "summary" not in body.get("reasoning", {})
    if expected_effort is None:
        assert "reasoning_effort" not in body
        assert "effort" not in body.get("reasoning", {})
    elif expected_path == "/v1/responses":
        assert body["reasoning"]["effort"] == expected_effort
    else:
        assert body["reasoning_effort"] == expected_effort


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "settings",
    [
        pytest.param(ModelSettings(extra_args={"reasoning_effort": "high"}), id="extra_args"),
        pytest.param(ModelSettings(extra_body={"reasoning_effort": "high"}), id="extra_body"),
    ],
)
async def test_runner_raw_effort_overrides_litellm_model_default(
    monkeypatch: pytest.MonkeyPatch, settings: ModelSettings
) -> None:
    captured: dict[str, object] = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)
        choice = Choices(index=0, message=Message(role="assistant", content="ok"))
        return ModelResponse(choices=[choice], usage=Usage(0, 0, 0))

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    await Runner.run(
        Agent(name="test", model="litellm/openai/gpt-6-astra"),
        "Hello",
        run_config=RunConfig(model_settings=settings, tracing_disabled=True),
    )

    assert captured["model"] == "openai/gpt-6-astra"
    assert captured["reasoning_effort"] == "high"


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_extra_body_is_forwarded(monkeypatch):
    """
    Forward `extra_body` via LiteLLM's dedicated kwarg.

    This ensures that provider-specific request fields stay nested under `extra_body`
    so LiteLLM can merge them into the upstream request body itself.
    """
    captured: dict[str, object] = {}

    async def fake_acompletion(model, messages=None, **kwargs):
        captured.update(kwargs)
        msg = Message(role="assistant", content="ok")
        choice = Choices(index=0, message=msg)
        return ModelResponse(choices=[choice], usage=Usage(0, 0, 0))

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    settings = ModelSettings(
        temperature=0.1, extra_body={"cached_content": "some_cache", "foo": 123}
    )
    model = LitellmModel(model="test-model")

    await model.get_response(
        system_instructions=None,
        input=[],
        model_settings=settings,
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
    )

    assert captured["extra_body"] == {"cached_content": "some_cache", "foo": 123}
    assert "cached_content" not in captured
    assert "foo" not in captured


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("override", [None, False])
async def test_function_tools_skip_litellm_proxy_mcp_discovery(monkeypatch, override):
    captured: dict[str, object] = {}

    async def fake_acompletion(model, messages=None, **kwargs):
        captured.update(kwargs)
        msg = Message(role="assistant", content="ok")
        choice = Choices(index=0, message=msg)
        return ModelResponse(choices=[choice], usage=Usage(0, 0, 0))

    @function_tool
    def lookup() -> str:
        """Return a deterministic result."""
        return "ok"

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    settings = ModelSettings(
        extra_args={"_skip_mcp_handler": override} if override is not None else None
    )
    model = LitellmModel(model="test-model")

    await model.get_response(
        system_instructions=None,
        input=[],
        model_settings=settings,
        tools=[lookup],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
    )

    assert captured["_skip_mcp_handler"] is (True if override is None else override)


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_extra_body_reasoning_effort_is_promoted(monkeypatch):
    """
    Ensure reasoning_effort from extra_body is promoted to the top-level parameter.
    """
    captured: dict[str, object] = {}

    async def fake_acompletion(model, messages=None, **kwargs):
        captured.update(kwargs)
        msg = Message(role="assistant", content="ok")
        choice = Choices(index=0, message=msg)
        return ModelResponse(choices=[choice], usage=Usage(0, 0, 0))

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    # GitHub issue context: https://github.com/openai/openai-agents-python/issues/1764.
    settings = ModelSettings(
        extra_body={"reasoning_effort": "none", "cached_content": "some_cache"}
    )
    model = LitellmModel(model="test-model")

    await model.get_response(
        system_instructions=None,
        input=[],
        model_settings=settings,
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
    )

    assert captured["reasoning_effort"] == "none"
    assert captured["extra_body"] == {"cached_content": "some_cache"}
    assert settings.extra_body == {"reasoning_effort": "none", "cached_content": "some_cache"}


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_reasoning_effort_prefers_model_settings(monkeypatch):
    """
    Verify explicit ModelSettings.reasoning takes precedence over extra_body entries.
    """
    from openai.types.shared import Reasoning

    captured: dict[str, object] = {}

    async def fake_acompletion(model, messages=None, **kwargs):
        captured.update(kwargs)
        msg = Message(role="assistant", content="ok")
        choice = Choices(index=0, message=msg)
        return ModelResponse(choices=[choice], usage=Usage(0, 0, 0))

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    settings = ModelSettings(
        reasoning=Reasoning(effort="low"),
        extra_body={"reasoning_effort": "high"},
    )
    model = LitellmModel(model="test-model")

    await model.get_response(
        system_instructions=None,
        input=[],
        model_settings=settings,
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
    )

    # reasoning_effort is string when no summary is provided (backward compatible)
    assert captured["reasoning_effort"] == "low"
    assert "extra_body" not in captured
    assert settings.extra_body == {"reasoning_effort": "high"}


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_extra_body_reasoning_effort_overrides_extra_args(monkeypatch):
    """
    Ensure extra_body reasoning_effort wins over extra_args when both are provided.
    """
    captured: dict[str, object] = {}

    async def fake_acompletion(model, messages=None, **kwargs):
        captured.update(kwargs)
        msg = Message(role="assistant", content="ok")
        choice = Choices(index=0, message=msg)
        return ModelResponse(choices=[choice], usage=Usage(0, 0, 0))

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    # GitHub issue context: https://github.com/openai/openai-agents-python/issues/1764.
    settings = ModelSettings(
        extra_body={"reasoning_effort": "none"},
        extra_args={"reasoning_effort": "low", "custom_param": "custom"},
    )
    model = LitellmModel(model="test-model")

    await model.get_response(
        system_instructions=None,
        input=[],
        model_settings=settings,
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
    )

    assert captured["reasoning_effort"] == "none"
    assert captured["custom_param"] == "custom"
    assert "extra_body" not in captured
    assert settings.extra_args == {"reasoning_effort": "low", "custom_param": "custom"}


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_extra_body_metadata_stays_nested(monkeypatch):
    """
    Keep extra_body metadata nested even when top-level metadata is also set.

    LiteLLM resolves top-level metadata and extra_body separately. Flattening the nested
    metadata dict loses the caller's intended request shape for OpenAI-compatible proxies.
    """
    captured: dict[str, object] = {}

    async def fake_acompletion(model, messages=None, **kwargs):
        captured.update(kwargs)
        msg = Message(role="assistant", content="ok")
        choice = Choices(index=0, message=msg)
        return ModelResponse(choices=[choice], usage=Usage(0, 0, 0))

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    settings = ModelSettings(
        metadata={"sdk": "agents"},
        extra_body={
            "metadata": {"trace_user_id": "user-123", "generation_id": "gen-456"},
            "cached_content": "some_cache",
        },
    )
    model = LitellmModel(model="test-model")

    await model.get_response(
        system_instructions=None,
        input=[],
        model_settings=settings,
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
    )

    assert captured["metadata"] == {"sdk": "agents"}
    assert captured["extra_body"] == {
        "metadata": {"trace_user_id": "user-123", "generation_id": "gen-456"},
        "cached_content": "some_cache",
    }


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_name",
    [
        "openai/gpt-5-mini",
        "anthropic/claude-sonnet-4-5",
        "gemini/gemini-2.5-pro",
    ],
)
async def test_reasoning_summary_uses_scalar_effort_and_warns(
    monkeypatch, caplog: pytest.LogCaptureFixture, model_name: str
):
    """
    Ensure reasoning.summary does not change the LiteLLM chat-completions argument shape.

    LitellmModel should continue to pass a scalar reasoning_effort value and warn that summary
    is ignored on this path, regardless of the provider encoded in the model string.
    """
    from openai.types.shared import Reasoning

    captured: dict[str, object] = {}

    async def fake_acompletion(model, messages=None, **kwargs):
        captured.update(kwargs)
        msg = Message(role="assistant", content="ok")
        choice = Choices(index=0, message=msg)
        return ModelResponse(choices=[choice], usage=Usage(0, 0, 0))

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    settings = ModelSettings(
        reasoning=Reasoning(effort="medium", summary="auto"),
    )
    model = LitellmModel(model=model_name)

    with caplog.at_level(logging.WARNING, logger="openai.agents"):
        await model.get_response(
            system_instructions=None,
            input=[],
            model_settings=settings,
            tools=[],
            output_schema=None,
            handoffs=[],
            tracing=ModelTracing.DISABLED,
            previous_response_id=None,
        )

    assert captured["reasoning_effort"] == "medium"
    warning_messages = [
        record.message
        for record in caplog.records
        if "does not forward Reasoning.summary" in record.message
    ]
    assert len(warning_messages) == 1
