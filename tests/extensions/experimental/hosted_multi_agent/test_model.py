from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import Mapping, Sequence
from types import SimpleNamespace
from typing import Any, cast

import pytest
from openai import omit
from openai.resources.beta.responses.responses import AsyncResponsesConnection
from openai.types.responses import (
    ResponseCompletedEvent,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
)
from openai.types.shared.reasoning import Reasoning

from agents import (
    Agent,
    MaxTurnsExceeded,
    ModelBehaviorError,
    ModelProvider,
    ModelSettings,
    ModelTimeoutError,
    ModelTracing,
    Plugin,
    RunConfig,
    RunContextWrapper,
    Runner,
    function_tool,
    handoff,
)
from agents.exceptions import UserError
from agents.extensions.experimental.hosted_multi_agent import (
    HostedMultiAgentConfig,
    OpenAIHostedMultiAgentModel,
    get_hosted_agent_metadata,
)
from agents.retry import ModelRetrySettings, RetryDecision, RetryPolicyContext
from agents.tool_context import ToolContext
from tests.test_error_logging_redaction import (
    _assert_detached_model_error,
    _assert_secret_absent_from_agents_traceback,
)
from tests.testing_processor import fetch_ordered_spans

pytestmark = pytest.mark.allow_call_model_methods


def _response(response_id: str, output: Sequence[object]) -> SimpleNamespace:
    return SimpleNamespace(id=response_id, output=list(output), usage=None)


def _usage(
    *,
    input_tokens: int,
    cached_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
    reasoning_tokens: int,
) -> SimpleNamespace:
    return SimpleNamespace(
        input_tokens=input_tokens,
        input_tokens_details=SimpleNamespace(
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
        ),
        output_tokens=output_tokens,
        output_tokens_details=SimpleNamespace(reasoning_tokens=reasoning_tokens),
        total_tokens=input_tokens + output_tokens,
    )


def _created(response_id: str, *, sequence_number: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        type="response.created",
        sequence_number=sequence_number,
        response=_response(response_id, []),
    )


def _done(item: object, *, sequence_number: int, output_index: int) -> SimpleNamespace:
    return SimpleNamespace(
        type="response.output_item.done",
        sequence_number=sequence_number,
        output_index=output_index,
        item=item,
        agent=getattr(item, "agent", None),
    )


def _completed(
    response_id: str,
    output: Sequence[object],
    *,
    sequence_number: int,
) -> SimpleNamespace:
    return SimpleNamespace(
        type="response.completed",
        sequence_number=sequence_number,
        response=_response(response_id, output),
    )


def _root_final_message(text: str = "done") -> dict[str, Any]:
    return {
        "id": "msg_root",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "agent": {"agent_name": "/root"},
        "phase": "final_answer",
        "content": [
            {
                "type": "output_text",
                "text": text,
                "annotations": [],
                "logprobs": [],
            }
        ],
    }


def _subagent_message(text: str = "working") -> dict[str, Any]:
    return {
        "id": "msg_subagent",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "agent": {"agent_name": "/root/researcher"},
        "phase": "commentary",
        "content": [
            {
                "type": "output_text",
                "text": text,
                "annotations": [],
                "logprobs": [],
            }
        ],
    }


def _tool_flow_events(
    response_id: str,
    first_items: Sequence[object],
    final_items: Sequence[object],
) -> list[object]:
    events: list[object] = [_created(response_id)]
    sequence_number = 1
    for output_index, item in enumerate(first_items):
        sequence_number += 1
        events.append(_done(item, sequence_number=sequence_number, output_index=output_index))
    sequence_number += 1
    events.append(
        SimpleNamespace(
            type="response.inject.created",
            sequence_number=sequence_number,
            response_id=response_id,
        )
    )
    for final_index, item in enumerate(final_items):
        sequence_number += 1
        events.append(
            _done(
                item,
                sequence_number=sequence_number,
                output_index=len(first_items) + final_index,
            )
        )
    sequence_number += 1
    events.append(
        _completed(
            response_id,
            [*first_items, *final_items],
            sequence_number=sequence_number,
        )
    )
    return events


class _DummyConnection:
    def __init__(self, events: Sequence[object]) -> None:
        self.events = deque(events)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, event: dict[str, Any]) -> None:
        self.sent.append(event)

    async def recv(self) -> object:
        if not self.events:
            raise RuntimeError("Dummy WebSocket event queue exhausted")
        return self.events.popleft()

    async def close(self) -> None:
        self.closed = True


class _DummyConnectionManager:
    def __init__(self, connection: _DummyConnection) -> None:
        self.connection = connection

    async def enter(self) -> _DummyConnection:
        return self.connection

    async def __aexit__(self, *_args: object) -> None:
        await self.connection.close()


class _DummyBetaResponses:
    def __init__(self, event_batches: Sequence[Sequence[object]]) -> None:
        self.connections = [_DummyConnection(events) for events in event_batches]
        self._available_connections = deque(self.connections)
        self.connect_calls: list[dict[str, Any]] = []

    def connect(self, **kwargs: Any) -> _DummyConnectionManager:
        self.connect_calls.append(kwargs)
        return _DummyConnectionManager(self._available_connections.popleft())


class _DummyClient:
    def __init__(self, event_batches: Sequence[Sequence[object]]) -> None:
        self.beta = SimpleNamespace(responses=_DummyBetaResponses(event_batches))


class _StaticModelProvider(ModelProvider):
    def __init__(self, model: OpenAIHostedMultiAgentModel) -> None:
        self.model = model
        self.requested_names: list[str | None] = []

    def get_model(self, model_name: str | None) -> OpenAIHostedMultiAgentModel:
        self.requested_names.append(model_name)
        return self.model


def _model(
    events: Sequence[object] | None = None,
    *,
    event_batches: Sequence[Sequence[object]] | None = None,
    config: HostedMultiAgentConfig | Mapping[str, Any] | None = None,
) -> tuple[OpenAIHostedMultiAgentModel, _DummyClient]:
    client = _DummyClient(event_batches or [events or []])
    model = OpenAIHostedMultiAgentModel(
        model="gpt-5.6-sol",
        openai_client=cast(Any, client),
        config=config,
    )
    return model, client


def test_build_request_enables_beta_and_preserves_context_management() -> None:
    model, _ = _model(config=HostedMultiAgentConfig(max_concurrent_subagents=2))

    kwargs = model._build_response_create_kwargs(
        system_instructions="delegate",
        input="hello",
        model_settings=ModelSettings(
            context_management=[{"type": "compaction", "compact_threshold": 10}]
        ),
        tools=[],
        output_schema=None,
        handoffs=[],
    )

    assert kwargs["multi_agent"] == {
        "enabled": True,
        "max_concurrent_subagents": 2,
    }
    assert kwargs["betas"] == ["responses_multi_agent=v1"]
    assert kwargs["context_management"] == [{"type": "compaction", "compact_threshold": 10}]


def test_model_accepts_config_mapping() -> None:
    model, _ = _model(config={"max_concurrent_subagents": 2})

    assert model.config == HostedMultiAgentConfig(max_concurrent_subagents=2)


def test_model_accepts_omitted_client() -> None:
    model = OpenAIHostedMultiAgentModel(
        model="gpt-5.6-sol",
        config={"max_concurrent_subagents": 2},
    )

    assert model._client is None


@pytest.mark.parametrize("value", [0, -1, True])
def test_config_rejects_non_positive_concurrency(value: int) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        HostedMultiAgentConfig(max_concurrent_subagents=value)


def test_reserved_settings_fail_before_transport() -> None:
    model, _ = _model()

    with pytest.raises(UserError, match="through OpenAIHostedMultiAgentModel"):
        model._build_response_create_kwargs(
            system_instructions=None,
            input="hello",
            model_settings=ModelSettings(extra_args={"multi_agent": {"enabled": True}}),
            tools=[],
            output_schema=None,
            handoffs=[],
        )

    with pytest.raises(UserError, match="max_tool_calls"):
        model._build_response_create_kwargs(
            system_instructions=None,
            input="hello",
            model_settings=ModelSettings(extra_args={"max_tool_calls": 1}),
            tools=[],
            output_schema=None,
            handoffs=[],
        )

    with pytest.raises(UserError, match="reasoning.summary"):
        model._build_response_create_kwargs(
            system_instructions=None,
            input="hello",
            model_settings=ModelSettings(reasoning=Reasoning(summary="auto")),
            tools=[],
            output_schema=None,
            handoffs=[],
        )


def test_sdk_handoffs_are_rejected() -> None:
    model, _ = _model()
    target = Agent(name="target")

    with pytest.raises(UserError, match="cannot be combined with SDK handoffs"):
        model._build_response_create_kwargs(
            system_instructions=None,
            input="hello",
            model_settings=ModelSettings(),
            tools=[],
            output_schema=None,
            handoffs=[handoff(target)],
        )


@pytest.mark.asyncio
async def test_runner_routes_subagent_tool_call_without_exposing_hosted_items() -> None:
    first_items = [
        {
            "id": "mac_1",
            "type": "multi_agent_call",
            "call_id": "call_spawn",
            "action": "spawn_agent",
            "arguments": "{}",
            "agent": {"agent_name": "/root"},
        },
        {
            "id": "fc_1",
            "type": "function_call",
            "call_id": "call_lookup",
            "name": "lookup_document",
            "arguments": '{"section":"alpha"}',
            "status": "completed",
            "agent": {"agent_name": "/root/researcher"},
        },
    ]
    final_items = [
        _subagent_message(),
        {
            "id": "maco_1",
            "type": "multi_agent_call_output",
            "call_id": "call_spawn",
            "action": "spawn_agent",
            "output": [],
            "agent": {"agent_name": "/root"},
        },
        _root_final_message(),
    ]
    model, client = _model(_tool_flow_events("resp_1", first_items, final_items))
    callers: list[str] = []

    @function_tool
    def lookup_document(ctx: ToolContext[Any], section: str) -> str:
        metadata = get_hosted_agent_metadata(ctx)
        assert metadata is not None
        callers.append(metadata.agent_name)
        return f"document:{section}"

    agent = Agent(
        name="SDK root",
        instructions="Delegate the lookup and synthesize the answer.",
        model=model,
        tools=[lookup_document],
    )

    result = await Runner.run(
        agent,
        "Compare alpha.",
        run_config=RunConfig(tracing_disabled=True),
    )

    assert result.final_output == "done"
    assert callers == ["/root/researcher"]
    assert [item.type for item in result.new_items] == [
        "tool_call_item",
        "tool_call_output_item",
        "message_output_item",
    ]

    connection = client.beta.responses.connections[0]
    assert connection.sent[0]["type"] == "response.create"
    assert "stream" not in connection.sent[0]
    assert "betas" not in connection.sent[0]
    assert connection.sent[1] == {
        "type": "response.inject",
        "response_id": "resp_1",
        "input": [
            {
                "type": "function_call_output",
                "call_id": "call_lookup",
                "output": "document:alpha",
            }
        ],
    }
    assert client.beta.responses.connect_calls[0]["extra_headers"]["OpenAI-Beta"] == (
        "responses_multi_agent=v1"
    )
    assert connection.closed


@pytest.mark.asyncio
async def test_runner_injects_two_subagent_calls_into_one_active_response() -> None:
    spawn = {
        "id": "mac_two",
        "type": "multi_agent_call",
        "call_id": "call_spawn_two",
        "action": "spawn_agent",
        "arguments": "{}",
        "agent": {"agent_name": "/root"},
    }
    alpha_call = {
        "id": "fc_alpha",
        "type": "function_call",
        "call_id": "call_alpha",
        "name": "get_proposal",
        "arguments": '{"proposal":"alpha"}',
        "status": "completed",
        "agent": {"agent_name": "/root/alpha"},
    }
    beta_call = {
        "id": "fc_beta",
        "type": "function_call",
        "call_id": "call_beta",
        "name": "get_proposal",
        "arguments": '{"proposal":"beta"}',
        "status": "completed",
        "agent": {"agent_name": "/root/beta"},
    }
    alpha_message = _subagent_message("alpha complete")
    alpha_message["id"] = "msg_alpha"
    alpha_message["agent"] = {"agent_name": "/root/alpha"}
    beta_message = _subagent_message("beta complete")
    beta_message["id"] = "msg_beta"
    beta_message["agent"] = {"agent_name": "/root/beta"}
    root_final = _root_final_message("comparison complete")
    output = [spawn, alpha_call, alpha_message, beta_call, beta_message, root_final]
    events = [
        _created("resp_two"),
        _done(spawn, sequence_number=2, output_index=0),
        _done(alpha_call, sequence_number=3, output_index=1),
        SimpleNamespace(
            type="response.inject.created",
            sequence_number=4,
            response_id="resp_two",
        ),
        _done(alpha_message, sequence_number=5, output_index=2),
        _done(beta_call, sequence_number=6, output_index=3),
        SimpleNamespace(
            type="response.inject.created",
            sequence_number=7,
            response_id="resp_two",
        ),
        _done(beta_message, sequence_number=8, output_index=4),
        _done(root_final, sequence_number=9, output_index=5),
        _completed("resp_two", output, sequence_number=10),
    ]
    model, client = _model(events)
    callers: list[str] = []

    @function_tool
    def get_proposal(ctx: ToolContext[Any], proposal: str) -> str:
        metadata = get_hosted_agent_metadata(ctx)
        assert metadata is not None
        callers.append(metadata.agent_name)
        return f"proposal:{proposal}"

    result = await Runner.run(
        Agent(name="SDK root", model=model, tools=[get_proposal]),
        "Compare both proposals.",
        run_config=RunConfig(tracing_disabled=True),
    )

    assert result.final_output == "comparison complete"
    assert callers == ["/root/alpha", "/root/beta"]
    inject_frames = [
        frame
        for frame in client.beta.responses.connections[0].sent
        if frame["type"] == "response.inject"
    ]
    assert [frame["input"][0]["call_id"] for frame in inject_frames] == [
        "call_alpha",
        "call_beta",
    ]
    assert [item.type for item in result.new_items] == [
        "tool_call_item",
        "tool_call_output_item",
        "tool_call_item",
        "tool_call_output_item",
        "message_output_item",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    ("filtered", "reports_usage", "invalid_report"),
    [
        (False, False, 0),
        (False, True, 0),
        (True, False, 0),
        (True, True, 0),
        (True, True, 1),
        (True, True, 2),
    ],
)
async def test_injection_failure_after_completion_starts_continuation_response(
    streamed: bool,
    filtered: bool,
    reports_usage: bool,
    invalid_report: int,
) -> None:
    function_call = {
        "id": "fc_fallback",
        "type": "function_call",
        "call_id": "call_fallback",
        "name": "lookup_document",
        "arguments": '{"section":"alpha"}',
        "status": "completed",
        "agent": {"agent_name": "/root/researcher"},
    }
    function_output = {
        "type": "function_call_output",
        "call_id": "call_fallback",
        "output": "document:alpha",
    }
    completed_first_response = _response("resp_old", [function_call])
    if reports_usage:
        completed_first_response.usage = _usage(
            input_tokens=12,
            cached_tokens=3,
            cache_write_tokens=1,
            output_tokens=4,
            reasoning_tokens=2,
        )
    first_events = [
        _created("resp_old"),
        _done(function_call, sequence_number=2, output_index=0),
        SimpleNamespace(
            type="response.completed",
            sequence_number=3,
            response=completed_first_response,
        ),
        SimpleNamespace(
            type="response.inject.failed",
            sequence_number=4,
            response_id="resp_old",
            input=[function_output],
            error=SimpleNamespace(
                code="response_already_completed",
                message="The response already completed.",
            ),
        ),
    ]
    final_message = _root_final_message("continued")
    completed_second_response = _response("resp_new", [final_message])
    if reports_usage:
        completed_second_response.usage = _usage(
            input_tokens=7,
            cached_tokens=2,
            cache_write_tokens=4,
            output_tokens=3,
            reasoning_tokens=1,
        )
    if invalid_report:
        bad = completed_first_response if invalid_report == 1 else completed_second_response
        bad.usage.output_tokens_details.reasoning_tokens = "invalid"
    second_events = [
        _created("resp_new"),
        _done(final_message, sequence_number=2, output_index=0),
        SimpleNamespace(
            type="response.completed",
            sequence_number=3,
            response=completed_second_response,
        ),
    ]
    model, client = _model([*first_events, *second_events])

    @function_tool
    def lookup_document(section: str) -> str:
        return f"document:{section}"

    agent = Agent(
        name="SDK root",
        model=model,
        model_settings=ModelSettings(store=False),
        tools=[lookup_document],
        plugins=[
            Plugin(
                name="test.policy",
                version="1",
                filter_assistant_text=lambda ctx, kind, parts: tuple(t.upper() for t in parts),
            )
        ]
        if filtered
        else [],
    )
    result: Any
    if streamed:
        result = Runner.run_streamed(
            agent,
            "Inspect alpha.",
            run_config=RunConfig(tracing_disabled=True),
        )
        _ = [event async for event in result.stream_events()]
    else:
        result = await Runner.run(
            agent,
            "Inspect alpha.",
            run_config=RunConfig(tracing_disabled=True),
        )

    assert result.final_output == ("CONTINUED" if filtered else "continued")
    if reports_usage:
        assert result.context_wrapper.usage.input_tokens == 19
        assert result.context_wrapper.usage.input_tokens_details.cached_tokens == 5
        assert (
            getattr(
                result.context_wrapper.usage.input_tokens_details,
                "cache_write_tokens",
                None,
            )
            == 5
        )
        assert result.context_wrapper.usage.output_tokens == 7
        expected_reasoning = {0: 3, 1: 1, 2: 2}[invalid_report]
        assert (
            result.context_wrapper.usage.output_tokens_details.reasoning_tokens
            == expected_reasoning
        )
        assert result.context_wrapper.usage.total_tokens == 26
        assert len(result.context_wrapper.usage.request_usage_entries) == 2
        assert [
            entry.total_tokens for entry in result.context_wrapper.usage.request_usage_entries
        ] == [16, 10]
    else:
        assert result.context_wrapper.usage.input_tokens == 0
        assert result.context_wrapper.usage.output_tokens == 0
        assert result.context_wrapper.usage.total_tokens == 0
        assert result.context_wrapper.usage.request_usage_entries == []
    assert result.context_wrapper.usage.requests == 2

    assert len(client.beta.responses.connections) == 1
    connection = client.beta.responses.connections[0]
    continuation_frame = connection.sent[2]
    assert continuation_frame["type"] == "response.create"
    assert continuation_frame["previous_response_id"] == "resp_old"
    assert continuation_frame["input"] == [function_output]
    assert connection.closed


@pytest.mark.asyncio
async def test_injection_failure_continues_with_conversation_without_previous_response_id() -> None:
    function_call = {
        "id": "fc_conversation",
        "type": "function_call",
        "call_id": "call_conversation",
        "name": "lookup_document",
        "arguments": '{"section":"alpha"}',
        "status": "completed",
        "agent": {"agent_name": "/root/researcher"},
    }
    function_output = {
        "type": "function_call_output",
        "call_id": "call_conversation",
        "output": "document:alpha",
    }
    final_message = _root_final_message("continued in conversation")
    model, client = _model(
        [
            _created("resp_conversation_old"),
            _done(function_call, sequence_number=2, output_index=0),
            _completed("resp_conversation_old", [function_call], sequence_number=3),
            SimpleNamespace(
                type="response.inject.failed",
                sequence_number=4,
                response_id="resp_conversation_old",
                input=[function_output],
                error=SimpleNamespace(
                    code="response_already_completed",
                    message="The response already completed.",
                ),
            ),
            _created("resp_conversation_new"),
            _done(final_message, sequence_number=2, output_index=0),
            _completed("resp_conversation_new", [final_message], sequence_number=3),
        ]
    )

    @function_tool
    def lookup_document(section: str) -> str:
        return f"document:{section}"

    result = await Runner.run(
        Agent(name="SDK root", model=model, tools=[lookup_document]),
        "Inspect alpha.",
        conversation_id="conv_123",
        run_config=RunConfig(tracing_disabled=True),
    )

    assert result.final_output == "continued in conversation"
    connection = client.beta.responses.connections[0]
    continuation_frame = connection.sent[2]
    assert continuation_frame["conversation"] == "conv_123"
    assert "previous_response_id" not in continuation_frame
    assert continuation_frame["input"] == [function_output]
    assert connection.closed


@pytest.mark.asyncio
async def test_nonrecoverable_injection_failure_closes_active_response() -> None:
    function_call = {
        "id": "fc_failed",
        "type": "function_call",
        "call_id": "call_failed",
        "name": "lookup_document",
        "arguments": '{"section":"alpha"}',
        "status": "completed",
        "agent": {"agent_name": "/root/researcher"},
    }
    events = [
        _created("resp_failed"),
        _done(function_call, sequence_number=2, output_index=0),
        SimpleNamespace(
            type="response.inject.failed",
            sequence_number=3,
            response_id="resp_failed",
            input=[],
            error=SimpleNamespace(code="response_not_found", message="Missing response."),
        ),
    ]
    model, client = _model(events)

    @function_tool
    def lookup_document(section: str) -> str:
        return f"document:{section}"

    with pytest.raises(UserError, match="response_not_found"):
        await Runner.run(
            Agent(name="SDK root", model=model, tools=[lookup_document]),
            "Inspect alpha.",
            run_config=RunConfig(tracing_disabled=True),
        )

    assert client.beta.responses.connections[0].closed
    assert model._active_response is None


@pytest.mark.asyncio
async def test_model_close_releases_paused_response() -> None:
    function_call = {
        "id": "fc_close",
        "type": "function_call",
        "call_id": "call_close",
        "name": "lookup_document",
        "arguments": '{"section":"alpha"}',
        "status": "completed",
        "agent": {"agent_name": "/root/researcher"},
    }
    model, client = _model(
        [
            _created("resp_close"),
            _done(function_call, sequence_number=2, output_index=0),
        ]
    )

    response = await model.get_response(
        system_instructions=None,
        input="Inspect alpha.",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
    )

    assert response.response_id == "resp_close"
    assert not client.beta.responses.connections[0].closed
    await model.close()
    assert client.beta.responses.connections[0].closed
    assert model._active_response is None


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_runner_closes_paused_response_when_max_turns_is_exceeded(
    streamed: bool,
) -> None:
    function_call = {
        "id": "fc_max_turns",
        "type": "function_call",
        "call_id": "call_max_turns",
        "name": "lookup_document",
        "arguments": '{"section":"alpha"}',
        "status": "completed",
        "agent": {"agent_name": "/root/researcher"},
    }
    model, client = _model(
        [
            _created("resp_max_turns"),
            _done(function_call, sequence_number=2, output_index=0),
        ]
    )

    @function_tool
    def lookup_document(section: str) -> str:
        return f"document:{section}"

    agent = Agent(name="SDK root", model=model, tools=[lookup_document])
    with pytest.raises(MaxTurnsExceeded):
        if streamed:
            result = Runner.run_streamed(
                agent,
                "Inspect alpha.",
                max_turns=1,
                run_config=RunConfig(tracing_disabled=True),
            )
            _ = [event async for event in result.stream_events()]
        else:
            await Runner.run(
                agent,
                "Inspect alpha.",
                max_turns=1,
                run_config=RunConfig(tracing_disabled=True),
            )

    assert client.beta.responses.connections[0].closed
    assert model._active_response is None


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("model_source", ["run_config", "agent"])
async def test_runner_cleans_up_provider_resolved_paused_response(
    streamed: bool,
    model_source: str,
) -> None:
    function_call = {
        "id": "fc_provider",
        "type": "function_call",
        "call_id": "call_provider",
        "name": "lookup_document",
        "arguments": '{"section":"alpha"}',
        "status": "completed",
        "agent": {"agent_name": "/root/researcher"},
    }
    model, client = _model(
        [
            _created("resp_provider"),
            _done(function_call, sequence_number=2, output_index=0),
        ]
    )
    provider = _StaticModelProvider(model)

    @function_tool
    def lookup_document(section: str) -> str:
        return f"document:{section}"

    agent = Agent(
        name="SDK root",
        model="hosted" if model_source == "agent" else "unused",
        tools=[lookup_document],
    )
    run_config = RunConfig(
        model="hosted" if model_source == "run_config" else None,
        model_provider=provider,
        tracing_disabled=True,
    )

    with pytest.raises(MaxTurnsExceeded):
        if streamed:
            result = Runner.run_streamed(
                agent,
                "Inspect alpha.",
                max_turns=1,
                run_config=run_config,
            )
            _ = [event async for event in result.stream_events()]
        else:
            await Runner.run(
                agent,
                "Inspect alpha.",
                max_turns=1,
                run_config=run_config,
            )

    assert provider.requested_names == ["hosted"]
    assert client.beta.responses.connections[0].closed
    assert model._active_response is None


@pytest.mark.asyncio
async def test_runner_closes_paused_response_when_tool_execution_fails() -> None:
    function_call = {
        "id": "fc_tool_failure",
        "type": "function_call",
        "call_id": "call_tool_failure",
        "name": "lookup_document",
        "arguments": '{"section":"alpha"}',
        "status": "completed",
        "agent": {"agent_name": "/root/researcher"},
    }
    recovered_message = _root_final_message("recovered")
    model, client = _model(
        event_batches=[
            [
                _created("resp_tool_failure"),
                _done(function_call, sequence_number=2, output_index=0),
            ],
            [
                _created("resp_recovered"),
                _done(recovered_message, sequence_number=2, output_index=0),
                _completed("resp_recovered", [recovered_message], sequence_number=3),
            ],
        ]
    )

    def lookup_document(section: str) -> str:
        raise RuntimeError(f"Unable to read {section}")

    tool = function_tool(lookup_document, failure_error_function=None)
    agent = Agent(name="SDK root", model=model, tools=[tool])
    with pytest.raises(UserError, match="Unable to read alpha"):
        await Runner.run(
            agent,
            "Inspect alpha.",
            run_config=RunConfig(tracing_disabled=True),
        )

    assert client.beta.responses.connections[0].closed
    assert model._active_response is None

    result = await Runner.run(
        agent,
        "Try again.",
        run_config=RunConfig(tracing_disabled=True),
    )

    assert result.final_output == "recovered"
    assert len(client.beta.responses.connect_calls) == 2
    assert client.beta.responses.connections[1].closed


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_concurrent_run_does_not_consume_or_close_paused_response(
    streamed: bool,
) -> None:
    function_call = {
        "id": "fc_concurrent",
        "type": "function_call",
        "call_id": "call_concurrent",
        "name": "lookup_document",
        "arguments": '{"section":"alpha"}',
        "status": "completed",
        "agent": {"agent_name": "/root/researcher"},
    }
    final_message = _root_final_message("continued")
    model, client = _model(_tool_flow_events("resp_concurrent", [function_call], [final_message]))
    tool_started = asyncio.Event()
    release_tool = asyncio.Event()

    @function_tool
    async def lookup_document(section: str) -> str:
        tool_started.set()
        await release_tool.wait()
        return f"document:{section}"

    agent = Agent(name="SDK root", model=model, tools=[lookup_document])
    shared_context = RunContextWrapper(context=None)

    async def run_agent(prompt: str) -> Any:
        if not streamed:
            return await Runner.run(
                agent,
                prompt,
                context=shared_context,
                run_config=RunConfig(tracing_disabled=True),
            )
        result = Runner.run_streamed(
            agent,
            prompt,
            context=shared_context,
            run_config=RunConfig(tracing_disabled=True),
        )
        _ = [event async for event in result.stream_events()]
        return result

    first_run = asyncio.create_task(run_agent("Inspect alpha."))
    await tool_started.wait()
    paused_response = model._active_response
    assert paused_response is not None

    try:
        with pytest.raises(UserError, match="another agent run"):
            await run_agent("Inspect beta.")

        assert model._active_response is paused_response
        assert len(client.beta.responses.connect_calls) == 1
        assert not client.beta.responses.connections[0].closed
    finally:
        release_tool.set()

    result = await first_run
    assert result.final_output == "continued"
    assert client.beta.responses.connections[0].closed


@pytest.mark.asyncio
async def test_non_root_and_unknown_items_are_filtered_from_model_response() -> None:
    output = [
        _subagent_message(),
        {"type": "future_beta_item", "id": "future_1"},
        _root_final_message(),
    ]
    model, _ = _model(
        [
            _created("resp_1"),
            *[
                _done(item, sequence_number=index + 2, output_index=index)
                for index, item in enumerate(output)
            ],
            _completed("resp_1", output, sequence_number=5),
        ]
    )

    response = await model.get_response(
        system_instructions=None,
        input="hello",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
    )

    assert len(response.output) == 1
    assert isinstance(response.output[0], ResponseOutputMessage)
    assert get_hosted_agent_metadata(response.output[0]) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("scope", ["agent", "run", "package", "disabled"])
async def test_hosted_plugin_approval_preflight(scope: str, streamed: bool) -> None:
    """Check resolved provider overrides and enabled functions before opening a socket."""
    model, client = _model(
        [
            _created("resp"),
            _completed("resp", [_root_final_message("ok")], sequence_number=2),
        ]
    )

    @function_tool(is_enabled=scope != "disabled")
    async def lookup() -> str:
        pytest.fail("The automatic function cannot run during preflight.")

    def policy(ctx, call):
        pytest.fail("Preflight must never make an approval decision.")

    plugin = Plugin[Any](name="demo.review", version="1", require_approval=policy)
    agent = Agent(
        name="a",
        model="hosted",
        model_settings=ModelSettings(store=False),
        plugins=[plugin]
        if scope == "agent"
        else [Plugin(name="demo.tools", version="1", tools=[lookup])]
        if scope == "package"
        else [],
        tools=[] if scope == "package" else [lookup],
    )
    config = RunConfig(
        model_provider=_StaticModelProvider(model),
        plugins=[] if scope == "agent" else [plugin],
    )

    async def run():
        if streamed:
            result = Runner.run_streamed(agent, "go", run_config=config)
            async for _ in result.stream_events():
                pass
            return result.final_output
        return (await Runner.run(agent, "go", run_config=config)).final_output

    if scope == "disabled":
        assert await run() == "ok"
        assert len(client.beta.responses.connect_calls) == 1
        return
    with pytest.raises(UserError, match="demo.review.*require_approval"):
        await run()
    assert client.beta.responses.connect_calls == []
    assert client.beta.responses.connections[0].sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "broken",
    [
        "message",
        "citation",
        "early_item",
        "missing_call",
        "missing_response",
        "bad_ack",
        "refusal",
        "failed",
        "incomplete",
    ],
)
async def test_filtered_hosted_invalid_reply(streamed: bool, broken: str) -> None:
    secret = "demo private value"
    message = _root_final_message(secret)
    if broken == "citation":
        message["content"][0]["annotations"] = [{"type": "url_citation", "title": secret}]
    else:
        del message["id"]
        if broken == "refusal":
            message["content"] = [{"type": "refusal", "refusal": secret}]
    status = broken if broken in {"failed", "incomplete"} else "completed"
    payload = {
        "id": "resp",
        "object": "response",
        "model": "demo",
        "created_at": 1,
        "status": status,
        "output": [message],
        "usage": {"input_tokens": 7, "output_tokens": 4, "total_tokens": 11},
    }
    decoder = AsyncResponsesConnection(cast(Any, _DummyConnection([])))
    terminal = decoder.parse_event(
        json.dumps(
            {
                "type": "response." + status,
                "sequence_number": 3,
                "response": payload,
            }
        )
    )
    events: list[object] = [_created("resp")]
    if broken == "early_item":
        events.append(_done(message, sequence_number=2, output_index=0))
    elif broken in {"missing_call", "missing_response", "bad_ack"}:
        # Protocol errors can retain the preceding valid message in the adapter.
        events.append(_done(_root_final_message(secret), sequence_number=2, output_index=0))
        if broken == "missing_call":
            call = {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "",
                "name": "lookup",
                "arguments": "{}",
                "status": "completed",
            }
            events.append(_done(call, sequence_number=3, output_index=1))
        elif broken == "missing_response":
            events.append(SimpleNamespace(type="response.completed", sequence_number=3))
        else:
            events.append(SimpleNamespace(type="response.inject.created", sequence_number=3))
    events.append(terminal)
    model, client = _model(events)
    seen = []

    def retry(ctx: RetryPolicyContext) -> RetryDecision:
        assert ctx.error.__cause__ is None and ctx.error.__context__ is None
        _assert_secret_absent_from_agents_traceback(ctx.error, secret, require_agents_frames=False)
        seen.append(ctx.error)
        return RetryDecision(retry=False)

    agent = Agent(
        name="a",
        model=model,
        model_settings=ModelSettings(
            store=False, retry=ModelRetrySettings(max_retries=1, policy=retry)
        ),
        plugins=[
            Plugin(
                name="app.private",
                version="1",
                filter_assistant_text=lambda c, k, p: ("safe",) * len(p),
            )
        ],
    )
    context = RunContextWrapper(None)
    with pytest.raises(ModelBehaviorError) as caught:
        if streamed:
            result = Runner.run_streamed(agent, "go", context=context)
            async for event in result.stream_events():
                assert event.type != "raw_response_event"
        else:
            await Runner.run(agent, "go", context=context)
    if status != "completed":
        assert f"response.{status}" in str(caught.value)
    if not streamed or broken in {"message", "refusal", "early_item", "citation"}:
        assert seen and all(isinstance(error, ModelBehaviorError) for error in seen)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    _assert_secret_absent_from_agents_traceback(caught.value, secret)
    (span,) = [s for s in fetch_ordered_spans() if s.span_data.type == "response"]
    assert secret not in str((caught.value, seen, span.export()))
    if broken not in {"early_item", "missing_call", "missing_response", "bad_ack"}:
        assert context.usage.requests == 1 and context.usage.total_tokens == 11
        assert span.span_data.usage is not None and span.span_data.usage["total_tokens"] == 11
    assert client.beta.responses.connections[0].closed


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("empty", [False, True])
async def test_filtered_hosted_beta_usage(streamed: bool, empty: bool) -> None:
    # The wire decoder can return partial BetaResponseUsage objects.
    payload = {
        "id": "resp_demo",
        "object": "response",
        "model": "demo",
        "created_at": 1,
        "status": "completed",
        "output": [_root_final_message("private value")],
        "usage": {}
        if empty
        else {
            "input_tokens": 7,
            "input_tokens_details": {"cached_tokens": "private value", "cache_write_tokens": 2},
            "output_tokens": 4,
            "output_tokens_details": {"reasoning_tokens": 2},
            "total_tokens": 11,
        },
    }
    decoder = AsyncResponsesConnection(cast(Any, _DummyConnection([])))
    event = decoder.parse_event(
        json.dumps(
            {
                "type": "response.completed",
                "sequence_number": 2,
                "response": payload,
            }
        )
    )
    model, _ = _model([_created("resp_demo"), event])
    agent = Agent(
        name="SDK root",
        model=model,
        model_settings=ModelSettings(store=False),
        plugins=[
            Plugin(
                name="test.policy",
                version="1",
                filter_assistant_text=lambda c, k, p: ("safe",) * len(p),
            )
        ],
    )
    if streamed:
        result = Runner.run_streamed(agent, "go")
        assert "".join([p async for p in result.stream_text()]) == "safe"
    else:
        result = await Runner.run(agent, "go")
    assert result.final_output == "safe"
    usage = result.context_wrapper.usage
    assert usage.requests == 1 and usage.total_tokens == (0 if empty else 11)
    assert usage.input_tokens_details.cached_tokens == 0
    assert usage.output_tokens_details.reasoning_tokens == (0 if empty else 2)
    assert "private value" not in str(result.raw_responses)


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["disconnect", "reported", "silent"])
@pytest.mark.parametrize("streamed", [False, True])
async def test_filtered_hosted_progress(terminal: str, streamed: bool) -> None:
    progress = _created("r1", sequence_number=2)
    progress.type = "response.in_progress"
    progress.response.usage = _usage(
        input_tokens=4, cached_tokens=1, cache_write_tokens=0, output_tokens=3, reasoning_tokens=2
    )
    events = [_created("r1"), progress]
    if terminal != "disconnect":
        final = _completed("r1", [_root_final_message("reply")], sequence_number=3)
        if terminal == "reported":
            final.response.usage = _usage(
                input_tokens=4,
                cached_tokens=1,
                cache_write_tokens=0,
                output_tokens=4,
                reasoning_tokens=2,
            )
        events.append(final)
    model, _ = _model(events)
    context = RunContextWrapper(None)
    agent = Agent(
        name="a",
        model=model,
        model_settings=ModelSettings(store=False),
        plugins=[Plugin(name="app.filter", version="1", filter_assistant_text=lambda c, k, p: p)],
    )

    async def go() -> Any:
        if streamed:
            result = Runner.run_streamed(agent, "go", context=context)
            return "".join([s async for s in result.stream_text()])
        return (await Runner.run(agent, "go", context=context)).final_output

    if terminal == "disconnect":
        with pytest.raises(RuntimeError):
            await go()
    else:
        assert await go() == "reply"
    assert context.usage.requests == 1
    assert context.usage.total_tokens == (8 if terminal == "reported" else 7)


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("terminal", ["invalid", "failed", "incomplete", "completed"])
@pytest.mark.parametrize("stop", ["dependency", "error", "timeout", "caller"])
async def test_filtered_hosted_terminal_close(
    monkeypatch: pytest.MonkeyPatch, streamed: bool, terminal: str, stop: str
) -> None:
    secret = "private reply"
    message = _root_final_message(secret)
    final = _completed("r1", [message], sequence_number=2)
    if terminal == "invalid":
        del message["id"]
    else:
        final.type = "response." + terminal
    final.response.usage = _usage(
        input_tokens=4, cached_tokens=1, cache_write_tokens=0, output_tokens=3, reasoning_tokens=2
    )
    model, client = _model([_created("r1"), final])
    connection = client.beta.responses.connections[0]
    closing: list[str] = []
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def close() -> None:
        closing.append("close")
        try:
            started.set()
            if stop in {"caller", "timeout"}:
                await release.wait()
            elif stop == "dependency":
                cancelled: asyncio.Future[None] = asyncio.get_running_loop().create_future()
                cancelled.cancel()
                await cancelled
            else:
                raise RuntimeError(secret)
        finally:
            finished.set()

    monkeypatch.setattr(connection, "close", close)
    retries: list[Exception] = []

    def retry(ctx: RetryPolicyContext) -> RetryDecision:
        retries.append(ctx.error)
        return RetryDecision(retry=False)

    agent = Agent(
        name="a",
        model=model,
        model_settings=ModelSettings(
            store=False,
            timeout=0.15 if stop == "timeout" else None,
            retry=ModelRetrySettings(max_retries=1, policy=retry),
        ),
        plugins=[
            Plugin(name="app.policy", version="1", filter_assistant_text=lambda c, k, p: ("safe",))
        ],
    )
    context = RunContextWrapper(None)
    if stop == "caller" and streamed:
        result = Runner.run_streamed(agent, "go", context=context)
        try:
            await asyncio.wait_for(started.wait(), 3)
            result.cancel()
            async for event in result.stream_events():
                assert event.type != "raw_response_event"
            assert not result.raw_responses and result.failure_stage is None
        finally:
            release.set()
            await asyncio.wait_for(finished.wait(), 3)
        assert closing == ["close"] and not retries
        assert context.usage.requests == 1 and context.usage.total_tokens == 7
        assert secret not in str([s.export() for s in fetch_ordered_spans()])
        return
    error_type = {"timeout": ModelTimeoutError, "caller": asyncio.CancelledError}.get(
        stop, ModelBehaviorError
    )
    try:
        with pytest.raises(error_type) as caught:
            if stop == "caller":
                run = asyncio.create_task(Runner.run(agent, "go", context=context))
                await asyncio.wait_for(started.wait(), 3)
                run.cancel()
                await run
            elif streamed:
                result = Runner.run_streamed(agent, "go", context=context)
                async for event in result.stream_events():
                    assert event.type != "raw_response_event"
            else:
                await Runner.run(agent, "go", context=context)
    finally:
        release.set()
        if closing:
            await asyncio.wait_for(finished.wait(), 3)
    assert closing == ["close"] and not retries
    if stop not in {"caller", "timeout"} and terminal in {"failed", "incomplete"}:
        assert f"response.{terminal}" in str(caught.value)
    _assert_detached_model_error(caught.value, secret)
    assert context.usage.requests == 1 and context.usage.total_tokens == 7
    (span,) = [s for s in fetch_ordered_spans() if s.span_data.type == "response"]
    assert span.span_data.usage is not None and span.span_data.usage["total_tokens"] == 7
    assert secret not in str(span.export())


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    ("last", "reports"),
    [
        (case, usage)
        for case in ("item", "denied", "frame", "decoder")
        for usage in ((7, 9), (None, 9), (7, None), (None, None))
    ]
    + [
        (case, (7, 9))
        for case in ("disconnect", "restart", "missing_id", "limit", "success", "late_call")
    ],
)
async def test_filtered_hosted_keeps_completed_requests(
    monkeypatch: pytest.MonkeyPatch,
    streamed: bool,
    reports: tuple[int | None, int | None],
    last: str,
) -> None:
    events: list[object] = []
    for i, tokens in enumerate(reports):
        resp = f"resp_{i}"
        call = {
            "id": f"fc_{i}",
            "type": "function_call",
            "call_id": f"call_{i}",
            "name": "lookup",
            "arguments": "{}",
            "status": "completed",
            "agent": {"agent_name": "/root/researcher"},
        }
        completed = _completed(resp, [call], sequence_number=3)
        if tokens is not None:
            completed.response.usage = _usage(
                input_tokens=tokens - 1,
                cached_tokens=0,
                cache_write_tokens=0,
                output_tokens=1,
                reasoning_tokens=0,
            )
        events.extend(
            [
                _created(resp),
                _done(call, sequence_number=2, output_index=0),
                completed,
                SimpleNamespace(
                    type="response.inject.failed",
                    sequence_number=4,
                    error=SimpleNamespace(code="response_already_completed"),
                ),
            ]
        )
    expected = [n for n in reports if n is not None]
    requests = len(reports)
    if last == "success":
        completed = _completed(
            "resp_last", [_root_final_message("private value")], sequence_number=2
        )
        completed.response.usage = _usage(
            input_tokens=10,
            cached_tokens=0,
            cache_write_tokens=0,
            output_tokens=1,
            reasoning_tokens=0,
        )
        events.extend([_created("resp_last"), completed])
        expected.append(11)
        requests += 1
    elif last == "limit":
        # After the second tool pause we have received only the first physical bill.
        requests = 1
        expected = expected[:1]
    elif last == "late_call":
        # Waiting for an acknowledgment must not authorize another logical tool pause.
        late = {**call, "id": "late", "call_id": "late"}
        events.insert(-1, _done(late, sequence_number=4, output_index=1))
    elif last == "denied":
        # Fail the injection after the provider already issued its last bill.
        cast(SimpleNamespace, events[-1]).error.code = "denied"
    elif last == "frame":
        broken = _completed("resp_last", [_root_final_message("private value")], sequence_number=2)
        broken.type = []
        broken.response.usage = _usage(
            input_tokens=10,
            cached_tokens=0,
            cache_write_tokens=0,
            output_tokens=1,
            reasoning_tokens=0,
        )
        events.extend([_created("resp_last"), broken])
        expected.append(11)
        requests += 1
    else:
        # A bad item can arrive before a usage report for this physical request.
        malformed = _root_final_message("private value")
        del malformed["id"]
        events.extend([_created("resp_last"), _done(malformed, sequence_number=2, output_index=0)])
    if last == "missing_id":
        cast(SimpleNamespace, events[-4]).response.id = None
    model, client = _model(events)

    if last in {"decoder", "disconnect", "restart"}:
        connection = client.beta.responses.connections[0]
        receive = connection.recv

        async def recv() -> object:
            if (last == "disconnect" and len(connection.events) == 3) or (
                last == "restart" and len(connection.events) == 2
            ):
                raise ConnectionError("disconnected")
            if len(connection.events) == 1:
                raise json.JSONDecodeError("invalid event", "private value", 0)
            return await receive()

        monkeypatch.setattr(connection, "recv", recv)

    calls = 0

    @function_tool
    async def lookup() -> str:
        nonlocal calls
        calls += 1
        return "ok"

    agent = Agent(
        name="a",
        model=model,
        tools=[lookup],
        model_settings=ModelSettings(store=False),
        plugins=[
            Plugin(
                name="app.private",
                version="1",
                filter_assistant_text=lambda c, k, p: ("safe",) * len(p),
            )
        ],
    )
    context = RunContextWrapper(None)
    max_turns = 2 if last == "limit" else 4

    async def run() -> Any:
        if streamed:
            result = Runner.run_streamed(agent, "go", context=context, max_turns=max_turns)
            async for _ in result.stream_events():
                pass
            return result
        return await Runner.run(agent, "go", context=context, max_turns=max_turns)

    expected_error = ConnectionError if last in {"disconnect", "restart"} else ModelBehaviorError
    # A streamed restart has already yielded a protected response. Preserve
    # the existing generic error after progress, including when usage is known.
    after_progress = streamed and last == "restart"
    if last == "success":
        assert (await run()).final_output == "safe"
    elif last == "limit":
        with pytest.raises(MaxTurnsExceeded):
            await run()
    else:
        with pytest.raises(RuntimeError if after_progress else expected_error) as caught:
            await run()
        if after_progress:
            assert str(caught.value) == "Error details are redacted."
    assert client.beta.responses.connections[0].closed
    assert calls == len(reports)
    assert context.usage.requests == requests
    assert context.usage.total_tokens == sum(expected)
    assert [e.total_tokens for e in context.usage.request_usage_entries] == expected
    spans = [s.span_data.usage for s in fetch_ordered_spans() if s.span_data.type == "response"]
    if last == "limit":
        # Logical pauses cost nothing. A completed request awaiting continuation
        # belongs in run totals, not on an already exported pause span.
        assert spans == [None, None]
    else:
        assert spans[-1]["requests"] == requests and spans[-1]["total_tokens"] == sum(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("timeout", [None, 2])
async def test_filtered_hosted_rejects_a_second_charge_at_invalid_pause(
    restart: bool, timeout: float | None
) -> None:
    call = {
        "type": "function_call",
        "id": "f",
        "name": "lookup",
        "arguments": "{}",
        "call_id": "c",
        "status": "completed",
    }
    usage = _usage(
        input_tokens=6, cached_tokens=1, cache_write_tokens=1, output_tokens=1, reasoning_tokens=0
    )
    progress = _created("s")
    events: list[object] = []
    if restart:
        done = _completed("r", [call], sequence_number=3)
        done.response.usage = usage
        ack = SimpleNamespace(
            type="response.inject.failed",
            sequence_number=4,
            error=SimpleNamespace(code="response_already_completed"),
        )
        events.extend([_created("r"), _done(call, sequence_number=2, output_index=0), done, ack])
    else:
        progress.response.usage = usage
    invalid = {**call, "id": "g", "call_id": "d", "status": "incomplete"}
    events.extend([progress, _done(invalid, sequence_number=2, output_index=0)])
    model, client = _model(events)

    calls: list[int] = []

    @function_tool
    async def lookup() -> str:
        calls.append(1)
        return "ok"

    agent = Agent(
        name="a",
        model=model,
        model_settings=ModelSettings(store=False, timeout=timeout),
        plugins=[Plugin(name="test", version="1", filter_assistant_text=lambda c, k, p: p)],
        tools=[lookup],
    )
    result = Runner.run_streamed(agent, "go", max_turns=2)
    with pytest.raises(ModelBehaviorError):
        async for _ in result.stream_events():
            pass
    assert len(calls) == int(restart)
    assert client.beta.responses.connections[0].closed
    charges = result.context_wrapper.usage
    assert (charges.requests, charges.total_tokens) == (1, 7)
    assert [entry.total_tokens for entry in charges.request_usage_entries] == [7]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("conflict", ["owner", "before_pause", "after_pause"])
async def test_filtered_hosted_rejects_an_ambiguous_pause(streamed: bool, conflict: str) -> None:
    call = {
        "id": "first",
        "type": "function_call",
        "call_id": "c1",
        "name": "lookup",
        "arguments": "{}",
        "status": "completed",
        "agent": {"agent_name": "/root/researcher"},
    }
    events: list[object] = [_created("r")]
    if conflict == "before_pause":
        events.append(_done(_root_final_message("private"), sequence_number=1, output_index=0))
    if conflict == "owner":
        events.append(_created("other"))
    events.append(_done(call, sequence_number=2, output_index=0))
    if conflict == "after_pause":
        events.append(
            _done({**call, "id": "second", "call_id": "c2"}, sequence_number=3, output_index=0)
        )
    events.append(_completed("r", [call], sequence_number=4))
    events.append(SimpleNamespace(type="response.inject.created", sequence_number=5))
    model, client = _model(events)
    actions: list[str] = []

    @function_tool
    async def lookup() -> str:
        actions.append("lookup")
        return "ok"

    agent = Agent(
        name="a",
        model=model,
        tools=[lookup],
        model_settings=ModelSettings(store=False),
        plugins=[
            Plugin(
                name="app.private",
                version="1",
                filter_assistant_text=lambda c, k, p: ("safe",) * len(p),
            )
        ],
    )
    with pytest.raises(ModelBehaviorError):
        if streamed:
            async for _ in Runner.run_streamed(agent, "go").stream_events():
                pass
        else:
            await Runner.run(agent, "go")
    assert actions == (["lookup"] if conflict == "after_pause" else [])
    assert client.beta.responses.connections[0].closed


@pytest.mark.asyncio
async def test_beta_usage_details_are_converted_to_stable_usage_types() -> None:
    final_message = _root_final_message("usage")
    terminal_response = _response("resp_usage", [final_message])
    terminal_response.usage = SimpleNamespace(
        input_tokens=12,
        input_tokens_details=SimpleNamespace(cached_tokens=3, cache_write_tokens=1),
        output_tokens=4,
        output_tokens_details=SimpleNamespace(reasoning_tokens=2),
        total_tokens=16,
    )
    model, _ = _model(
        [
            _created("resp_usage"),
            _done(final_message, sequence_number=2, output_index=0),
            SimpleNamespace(
                type="response.completed",
                sequence_number=3,
                response=terminal_response,
            ),
        ]
    )

    response = await model.get_response(
        system_instructions=None,
        input="hello",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
    )

    assert response.usage.input_tokens == 12
    assert response.usage.input_tokens_details.cached_tokens == 3
    assert response.usage.output_tokens_details.reasoning_tokens == 2


@pytest.mark.asyncio
async def test_stream_preserves_hosted_raw_event_and_normalizes_root_output() -> None:
    output = [_subagent_message(), _root_final_message()]
    model, _ = _model(
        [
            _created("resp_stream"),
            _done(output[0], sequence_number=2, output_index=0),
            _done(output[1], sequence_number=3, output_index=1),
            _completed("resp_stream", output, sequence_number=4),
        ]
    )
    events = [
        event
        async for event in model.stream_response(
            system_instructions=None,
            input="hello",
            model_settings=ModelSettings(),
            tools=[],
            output_schema=None,
            handoffs=[],
            tracing=ModelTracing.DISABLED,
        )
    ]

    done_events = [event for event in events if isinstance(event, ResponseOutputItemDoneEvent)]
    assert len(done_events) == 1
    assert isinstance(done_events[0].item, ResponseOutputMessage)
    raw_subagent_event = next(
        event
        for event in events
        if getattr(event, "type", None) == "response.output_item.done"
        and not isinstance(event, ResponseOutputItemDoneEvent)
    )
    assert get_hosted_agent_metadata(cast(Any, raw_subagent_event).item) is not None
    completed_event = next(event for event in events if isinstance(event, ResponseCompletedEvent))
    assert len(completed_event.response.output) == 1
    assert isinstance(completed_event.response.output[0], ResponseOutputMessage)


@pytest.mark.asyncio
async def test_streamed_runner_routes_tools_and_emits_raw_hosted_items() -> None:
    first_items = [
        {
            "id": "mac_stream",
            "type": "multi_agent_call",
            "call_id": "call_spawn_stream",
            "action": "spawn_agent",
            "arguments": "{}",
            "agent": {"agent_name": "/root"},
        },
        {
            "id": "fc_stream",
            "type": "function_call",
            "call_id": "call_lookup_stream",
            "name": "lookup_document",
            "arguments": '{"section":"beta"}',
            "status": "completed",
            "agent": {"agent_name": "/root/reviewer"},
        },
    ]
    final_items = [_subagent_message("review complete"), _root_final_message("stream done")]
    model, _ = _model(_tool_flow_events("resp_stream", first_items, final_items))
    callers: list[str] = []

    @function_tool
    def lookup_document(ctx: ToolContext[Any], section: str) -> str:
        metadata = get_hosted_agent_metadata(ctx)
        assert metadata is not None
        callers.append(metadata.agent_name)
        return f"document:{section}"

    agent = Agent(
        name="SDK root",
        instructions="Delegate and synthesize.",
        model=model,
        tools=[lookup_document],
    )
    result = Runner.run_streamed(
        agent,
        "Compare beta.",
        run_config=RunConfig(tracing_disabled=True),
    )
    events = [event async for event in result.stream_events()]

    assert result.final_output == "stream done"
    assert callers == ["/root/reviewer"]
    assert any(
        event.type == "raw_response_event"
        and getattr(event.data, "type", None) == "response.output_item.done"
        and getattr(event.data, "item", {}).get("type") == "multi_agent_call"
        for event in events
    )


def test_tools_with_approval_settings_are_rejected_before_transport() -> None:
    model, client = _model()

    async def requires_approval(
        _ctx: Any,
        _params: dict[str, Any],
        _call_id: str,
    ) -> bool:
        return False

    @function_tool(needs_approval=True)
    def always_sensitive(section: str) -> str:
        return f"sensitive:{section}"

    @function_tool(needs_approval=requires_approval)
    def dynamically_sensitive(section: str) -> str:
        return f"sensitive:{section}"

    for tool in (always_sensitive, dynamically_sensitive):
        with pytest.raises(UserError, match="does not support SDK tool approval interruptions"):
            model._build_response_create_kwargs(
                system_instructions=None,
                input="hello",
                model_settings=ModelSettings(),
                tools=[tool],
                output_schema=None,
                handoffs=[],
            )

    assert client.beta.responses.connect_calls == []


def test_default_config_omits_service_default_concurrency() -> None:
    model, _ = _model()
    kwargs = model._build_response_create_kwargs(
        system_instructions=None,
        input="hello",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
    )

    assert kwargs["multi_agent"] == {"enabled": True}
    assert kwargs["stream"] is omit
