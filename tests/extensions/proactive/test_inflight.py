"""Fence additional model calls and settle the local commit even under cancellation."""

from __future__ import annotations

import asyncio
import contextvars
import gc
import json
import sqlite3
import sys
import threading
import weakref
from collections.abc import AsyncGenerator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from unittest.mock import AsyncMock, MagicMock

import pytest
from openai.types.responses import (
    ResponseCompletedEvent,
    ResponseComputerToolCall,
    ResponseCustomToolCall,
    ResponseFunctionShellToolCall,
    ResponseFunctionShellToolCallOutput,
    ResponseFunctionToolCallOutputItem,
    ResponseTextDeltaEvent,
    ResponseToolSearchCall,
    ResponseToolSearchOutputItem,
)
from openai.types.responses.response_function_shell_tool_call import Action as ShellAction
from openai.types.responses.response_output_item import (
    LocalShellCall,
    LocalShellCallOutput,
    McpApprovalRequest,
    McpApprovalResponse,
    McpCall,
)
from pydantic import BaseModel, ConfigDict, TypeAdapter, field_serializer, field_validator

from agents import (
    Agent,
    AgentBase,
    ApplyPatchOperation,
    ApplyPatchTool,
    ComputerTool,
    CustomTool,
    FunctionTool,
    GuardrailFunctionOutput,
    HostedMCPTool,
    InputGuardrailTripwireTriggered,
    MCPToolApprovalFunctionResult,
    MCPToolApprovalRequest,
    ModelBehaviorError,
    ModelTimeoutError,
    RetryDecision,
    RetryPolicyContext,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    ShellTool,
    SQLiteSession,
    ToolExecutionConfig,
    ToolsToFinalOutputResult,
    ToolTimeoutError,
    TResponseInputItem,
    UserError,
    function_tool,
    input_guardrail,
    output_guardrail,
    tool_namespace,
)
from agents.exceptions import BaseExceptionGroup, _walk_checked_errors
from agents.extensions.proactive import (
    Assistant,
    Changes,
    Check,
    CheckView,
    Conflict,
    Decision,
    Delivery,
    DeliveryResult,
    Outcome,
    Scope,
    TurnRejected,
    decide,
)
from agents.extensions.proactive._sdk import SnapshotCheck, _ProviderCheck
from agents.extensions.proactive._store import Store
from agents.items import TResponseOutputItem, TResponseStreamEvent
from agents.mcp import MCPServer
from agents.mcp._compat import MCP_V2, MCPError
from agents.mcp.util import MCPToolMetaContext
from agents.realtime import RealtimeAgent, RealtimeRunner
from agents.realtime.testing import ScriptedRealtimeModel
from agents.run_config import CallModelData, ModelInputData
from agents.run_internal import tool_execution
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call
from agents.tool import CustomToolOnApprovalFunctionResult
from agents.tool_context import ToolContext
from tests.mcp.helpers import FakeMCPServer
from tests.mcp.model_compat import CallToolResult, ListToolsResult, Tool
from tests.mcp.test_list_page_limits import list_page, make_server
from tests.mcp.test_streamable_http_session_recovery import Peer
from tests.model_test_helpers import get_exact_output_stream_step, get_response_obj
from tests.test_computer_action import LoggingAsyncComputer
from tests.test_native_tool_failure_history import _native_tool

if TYPE_CHECKING:
    import httpx2 as http
else:
    from agents.mcp._compat import MCP_HTTPX as http

OWNER = Scope(tenant="store", user="alice", case="support")
SETTINGS = OWNER.model_copy(update={"case": "settings"})


@contextmanager
def fresh_tasks(share: Literal["siblings", "all"] | None = None) -> Iterator[None]:
    """Use fresh contexts per task, per group of siblings or across the whole run."""
    loop = asyncio.get_running_loop()
    original = loop.get_task_factory()
    contexts: dict[asyncio.Task[Any] | None, contextvars.Context] = {}

    def factory(loop: asyncio.AbstractEventLoop, coro: Any, **kwargs: Any) -> asyncio.Task[Any]:
        if share:
            parent = asyncio.current_task() if share == "siblings" else None
            kwargs["context"] = contexts.setdefault(parent, contextvars.Context())
            return asyncio.Task(coro, loop=loop, **kwargs)
        kwargs.pop("context", None)
        return contextvars.Context().run(lambda: asyncio.Task(coro, loop=loop, **kwargs))

    loop.set_task_factory(factory)
    try:
        yield
    finally:
        loop.set_task_factory(original)


@pytest.mark.parametrize(
    ("stage", "nested"),
    [
        ("guardrail", None),
        ("start", None),
        ("first", None),
        ("second", None),
        ("third", None),
        ("enabled", None),
        ("first_enabled", None),
        ("schema", "stream"),
        ("guardrail", "stream"),
        ("instructions", "direct"),
        ("instructions", "stream"),
    ],
)
async def test_forgetting_during_turn_setup_stops_the_next_callback(
    tmp_path: Path, stage: str, nested: str | None
) -> None:
    app = Assistant(tmp_path / "state")
    await app.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    await app.run(
        Agent(name="Chat", model=ScriptedModel([[assistant_message("Pip")]])),
        "My pet",
        scope=OWNER,
        channel="chat",
        request_id="seed",
    )
    callbacks: list[str] = []

    async def record(name: str) -> None:
        callbacks.append(name)
        if stage == name:
            await app.set_memory(SETTINGS, "pet", None, source_id="edit", expected_revision=1)

    @input_guardrail(run_in_parallel=False)
    async def allow(context: Any, agent: Agent[Any], input: Any) -> GuardrailFunctionOutput:
        await record("guardrail")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    class Hooks(RunHooks[Any]):
        async def on_agent_start(self, *args: Any, **kwargs: Any) -> None:
            await record("start")

        async def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
            await record("model")

    async def enabled(context: Any, agent: AgentBase[Any]) -> bool:
        await record("enabled")
        return True

    @function_tool(is_enabled=enabled)
    async def check() -> None:
        pass

    async def instructions(context: Any, agent: Agent[Any]) -> str:
        await record("instructions")
        return "Help with pets."

    async def filter_tool(ctx: Any, item: Any) -> bool:
        await record(item.name)
        return True

    servers: list[MCPServer] = []
    if stage in ("first", "second", "third"):
        for names in (("first", "second"), ("third",)):
            server = FakeMCPServer(tool_filter=filter_tool, server_name=names[0])
            for name in names:
                server.add_tool(name, {"type": "object", "properties": {}})
            servers.append(server)

    model = ScriptedModel([[assistant_message("unexpected")]])
    agent = Agent[Any](
        name="Support",
        model=model,
        instructions=instructions,
        tools=[check],
        input_guardrails=[allow],
        mcp_servers=servers,
    )
    if stage == "first_enabled":

        def first_enabled(context: Any, agent: AgentBase[Any]) -> bool:
            callbacks.append("first_enabled")
            _forget_during_validation(app)
            return True

        @function_tool(is_enabled=first_enabled)
        def another() -> None:
            pass

        agent.tools.insert(0, another)
    if stage == "schema":

        def customize_schema(schema: dict[str, Any]) -> None:
            if "start" in callbacks and stage not in callbacks:
                callbacks.append("schema")
                _forget_during_validation(app)

        class Result(BaseModel):
            model_config = ConfigDict(json_schema_extra=customize_schema)
            answer: str

        agent.output_type = Result
    hooks = Hooks()
    if nested:
        tool = agent.as_tool(
            "help",
            "Help",
            hooks=hooks,
            on_stream=(lambda event: None) if nested == "stream" else None,
        )
        parent = ScriptedModel([[function_call("help", {"input": "Pip"}, call_id="one")]])
        agent = Agent(name="Parent", model=parent, tools=[tool])
    with fresh_tasks(), pytest.raises(Conflict):
        await app.run(
            agent,
            "Check my pet",
            scope=OWNER,
            channel="chat",
            request_id="next",
            hooks=None if nested else hooks,
        )
    assert callbacks[-1] == stage
    assert not model.calls and len(await app.history(OWNER, "chat")) == 2


@pytest.mark.parametrize("boundary", ["response", "hook"])
async def test_forgotten_data_cannot_trigger_a_function_tool(tmp_path: Path, boundary: str) -> None:
    path = tmp_path / "state"
    assistant, editor = Assistant(path), Assistant(path)
    await assistant.set_memory(OWNER, "pet", "OldName", source_id="initial", expected_revision=0)
    sent: list[str] = []

    @function_tool
    async def send(name: str) -> None:
        sent.append(name)

    async def forget() -> None:
        await editor.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)

    async def respond(call: ModelCall) -> ModelStep:
        if boundary == "response":
            await forget()
        return ModelStep(output=[function_call("send", {"name": "OldName"}, call_id="send")])

    class Editor(RunHooks[Any]):
        async def on_tool_start(self, *args: Any, **kwargs: Any) -> None:
            await forget()

    model = ScriptedModel([ModelStep.respond(respond), [assistant_message("Done")]])
    with pytest.raises(Conflict):
        await assistant.run(
            Agent(name="Support", model=model, tools=[send]),
            "Check my pet",
            scope=OWNER,
            channel="chat",
            request_id="one",
            hooks=Editor() if boundary == "hook" else None,
        )
    assert not sent
    assert not await assistant.history(OWNER, "chat")


def _forget_during_validation(app: Assistant) -> None:
    edit = app.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(asyncio.run, edit).result(timeout=5)


@pytest.mark.parametrize("kind", ["sync", "async", "agent", "mcp"])
async def test_disabling_function_during_preparation_stops_handler(
    tmp_path: Path, kind: str
) -> None:
    app = Assistant(tmp_path / "state")
    calls: list[str] = []

    class Query(BaseModel):
        name: str

        @field_validator("name")
        @classmethod
        def disable(cls, name: str) -> str:
            lookup.is_enabled = False
            return name

    def read(query: Query) -> None:
        calls.append(query.name)

    async def read_async(query: Query) -> None:
        read(query)

    async def metadata(ctx: MCPToolMetaContext) -> None:
        lookup.is_enabled = False

    arguments: dict[str, Any] = {"name": "Pip"}
    child = ScriptedModel([[assistant_message("found")]])
    server = FakeMCPServer(tool_meta_resolver=metadata)
    if kind == "agent":
        lookup = Agent(name="Child", model=child).as_tool("lookup", "Find", parameters=Query)
    elif kind == "mcp":
        server.add_tool("lookup", {"type": "object", "properties": {"name": {"type": "string"}}})
        fetcher = Agent[None](name="Discovery", mcp_servers=[server])
        (discovered,) = await fetcher.get_mcp_tools(RunContextWrapper(context=None))
        assert isinstance(discovered, FunctionTool)
        lookup = discovered
    else:
        handler = read if kind == "sync" else read_async
        handler.__annotations__["query"] = Query
        lookup = function_tool(handler, name_override="lookup")
        arguments = {"query": arguments}
    model = ScriptedModel(
        [
            [function_call("lookup", arguments, call_id="one")],
            [assistant_message("done")],
        ]
    )
    with pytest.raises(ModelBehaviorError):
        await app.run(
            Agent(name="Support", model=model, tools=[lookup]),
            "Look up my pet",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert not lookup.is_enabled and len(model.calls) == 1
    assert not calls and not child.calls and not server.tool_calls
    assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize("next_step", ["handler", "serializer", "builder"])
async def test_recheck_after_preparing_tool_arguments(tmp_path: Path, next_step: str) -> None:
    app = Assistant(tmp_path / "state")
    await app.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    seen: list[str] = []

    class Query(BaseModel):
        name: str

        @field_validator("name")
        @classmethod
        def validate_name(cls, name: str) -> str:
            if next_step != "builder":
                _forget_during_validation(app)
            return name

        @field_serializer("name")
        def encode(self, name: str) -> str:
            if next_step == "builder":
                _forget_during_validation(app)
            else:
                seen.append(name)
            return name

    def build(options: Any) -> str:
        seen.append(options["params"]["name"])
        return "find"

    async def lookup(query: Query) -> str:
        seen.append(query.name)
        return "found"

    if next_step == "handler":
        # Resolve the local class before the decorator reads postponed annotations.
        lookup.__annotations__["query"] = Query
        tool = function_tool(lookup)
        arguments: dict[str, Any] = {"query": {"name": "Pip"}}
    else:
        child = Agent(name="Child", model=ScriptedModel([]))
        tool = child.as_tool("lookup", "Look up", parameters=Query, input_builder=build)
        arguments = {"name": "Pip"}
    parent = ScriptedModel([[function_call("lookup", arguments, call_id="one")]])
    with pytest.raises(Conflict):
        await app.run(
            Agent(name="Parent", model=parent, tools=[tool]),
            "Find my pet",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert not seen and not await app.history(OWNER, "chat")


@pytest.mark.parametrize("stage", ["tool", "validate", "revalidate", "encode", "ok"])
async def test_recheck_before_converting_tool_output(tmp_path: Path, stage: str) -> None:
    on_loop: list[str] = []
    calls: list[str] = []

    def clock() -> datetime:
        if (
            calls
            and calls[-1] == "revalidate"
            and threading.current_thread() is threading.main_thread()
        ):
            on_loop.append("before serialization")
        return datetime.now(timezone.utc)

    app = Assistant(tmp_path / "state", clock=clock)
    await app.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)

    class Result(BaseModel):
        model_config = ConfigDict(revalidate_instances="always")
        name: str

        @field_validator("name")
        @classmethod
        def validate_name(cls, name: str) -> str:
            calls.append("revalidate" if calls else "validate")
            if stage == calls[-1]:
                _forget_during_validation(app)
            return name

        @field_serializer("name")
        def encode(self, name: str) -> str:
            calls.append("encode")
            if stage == "encode":
                raise ValueError(name)
            return name

    @function_tool(output_type=Result)
    async def lookup() -> dict[str, str]:
        if stage == "tool":
            await app.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
        return {"name": "Pip"}

    model = ScriptedModel(
        [[function_call("lookup", {}, call_id="one")], [assistant_message("done")]]
    )
    expected = {"tool": [], "validate": ["validate"], "revalidate": ["validate", "revalidate"]}
    failure = Conflict if stage in expected else UserError
    with pytest.raises(failure) if stage != "ok" else nullcontext() as caught:
        await app.run(
            Agent(name="Parent", model=model, tools=[lookup]),
            "Find my pet",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert calls == expected.get(stage, ["validate", "revalidate", "encode"])
    assert not on_loop
    if stage == "encode":
        assert caught is not None and "Pip" not in str(caught.value)
        assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert len(model.calls) == (2 if stage == "ok" else 1)
    assert bool(await app.history(OWNER, "chat")) == (stage == "ok")


@pytest.mark.parametrize("kind", ["custom", "computer", "patch", "local_shell", "shell"])
async def test_forgotten_data_cannot_trigger_a_native_tool(tmp_path: Path, kind: str) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "OldName", source_id="initial", expected_revision=0)
    effects: list[str] = []
    tool, call = _native_tool(kind, None, effects)
    if kind == "shell":
        call = ResponseFunctionShellToolCall(
            id="native",
            call_id="native",
            type="shell_call",
            status="completed",
            action=ShellAction(commands=["OldName"]),
        )

    class Editor(RunHooks[Any]):
        async def on_tool_start(self, *args: Any, **kwargs: Any) -> None:
            await assistant.set_memory(
                SETTINGS, "pet", None, source_id="forget", expected_revision=1
            )

    model = ScriptedModel([[call], [assistant_message("Done")]])
    with pytest.raises(Conflict):
        await assistant.run(
            Agent(name="Support", model=model, tools=[tool]),
            "Check my pet",
            scope=OWNER,
            channel="chat",
            request_id="one",
            hooks=Editor(),
        )
    assert not effects
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("forget", [False, True])
async def test_hosted_approval_rechecks_after_local_tools(tmp_path: Path, forget: bool) -> None:
    app = Assistant(tmp_path / "state")
    await app.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    reviewed: list[str] = []

    @function_tool
    async def update() -> str:
        if forget:
            await app.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
        return "Done"

    def review(request: MCPToolApprovalRequest) -> MCPToolApprovalFunctionResult:
        reviewed.append(request.data.arguments)
        return {"approve": False}

    hosted = HostedMCPTool(
        tool_config={
            "type": "mcp",
            "server_label": "pets",
            "server_url": "https://example.com",
            "require_approval": "always",
        },
        on_approval_request=review,
    )
    request = McpApprovalRequest(
        id="request",
        type="mcp_approval_request",
        server_label="pets",
        name="register",
        arguments='{"pet":"Pip"}',
    )
    model = ScriptedModel(
        [
            [function_call("update", {}, call_id="update"), request],
            [assistant_message("Done")],
        ]
    )
    run = app.run(
        Agent(name="Support", model=model, tools=[hosted, update]),
        "Check my pet",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    if forget:
        with pytest.raises(Conflict):
            await run
        assert not reviewed and len(model.calls) == 1
        assert not await app.history(OWNER, "chat")
    else:
        assert (await run).output == "Done"
        assert reviewed == [request.arguments]


@pytest.mark.parametrize(
    ("kind", "target"),
    [
        ("shell", {"action": {"commands": []}}),
        ("shell", {"environment": {"type": "container_reference", "container_id": "remote"}}),
        ("shell", {"container_id": "remote", "environment": {"type": "local"}}),
        ("local_shell", {"container_id": "remote"}),
        ("shell", {"execution": "server"}),
        ("local_shell", {"execution": "server"}),
        ("shell", {"name": "other"}),
        ("shell", {"server_label": "remote"}),
        ("custom", {"execution": "server"}),
        ("custom", {"approval_request_id": "other"}),
        ("patch", {"server_label": "remote"}),
        ("patch", {"operation": {"type": "delete_file", "path": "note", "call_id": "first"}}),
        ("computer", {"container_id": "remote"}),
        (
            "computer",
            {"action": {"type": "screenshot", "caller": {"type": "program", "caller_id": "other"}}},
        ),
    ],
)
async def test_invalid_local_batch_stops_before_the_first_action(
    tmp_path: Path, kind: str, target: dict[str, Any]
) -> None:
    effects: list[str] = []
    tool, first = _native_tool(kind, None, effects)
    if kind == "shell":
        first = ResponseFunctionShellToolCall(
            id="first",
            call_id="first",
            type="shell_call",
            status="completed",
            action=ShellAction(commands=["check"]),
        )
    second = type(first).model_validate(
        {**first.model_dump(), "id": "second", "call_id": "second", **target}
    )
    app = Assistant(tmp_path / "state")
    with pytest.raises(ModelBehaviorError) as caught:
        await app.run(
            Agent(name="Support", tools=[tool], model=ScriptedModel([[first, second]])),
            "Check my pet",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert not effects and caught.value.run_data is None
    assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize("legacy_shell", [False, True])
async def test_local_call_with_provider_result_stops_dispatch(
    tmp_path: Path, legacy_shell: bool
) -> None:
    effects: list[str] = []

    @function_tool
    def record() -> str:
        effects.append("record")
        return "ok"

    shell, local_call = _native_tool("local_shell", None, effects)
    result = (
        LocalShellCallOutput(type="local_shell_call_output", id=local_call.call_id, output="done")
        if legacy_shell
        else ResponseFunctionToolCallOutputItem(
            type="function_call_output",
            id="result",
            call_id="one",
            status="completed",
            output="done",
        )
    )
    model = ScriptedModel(
        [
            [function_call("record", {}, call_id="one"), result, local_call],
            [assistant_message("done")],
        ]
    )
    app = Assistant(tmp_path / "state")
    with pytest.raises(ModelBehaviorError):
        await app.run(
            Agent(name="Worker", tools=[record, shell], model=model),
            "Check status",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert not effects and len(model.calls) == 1
    assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize("reuse", ["call", "result", "neither"])
async def test_unreplayed_result_reserves_its_id(tmp_path: Path, reuse: str) -> None:
    effects: list[str] = []

    @function_tool
    def record(step: str) -> str:
        effects.append(step)
        return "ok"

    reserved = "reserved"
    result = ResponseFunctionToolCallOutputItem(
        type="function_call_output",
        id="item",
        call_id=reserved,
        status="completed",
        output="done",
    )
    next_id = reserved if reuse == "call" else "second"
    second: list[TResponseOutputItem] = [function_call("record", {"step": "next"}, call_id=next_id)]
    if reuse == "result":
        second.append(result.model_copy(update={"id": "other", "output": "changed"}))
    model = ScriptedModel(
        [
            [result, function_call("record", {"step": "first"}, call_id="first")],
            second,
            [assistant_message("done")],
        ]
    )
    app = Assistant(tmp_path / "state")
    turn = app.run(
        Agent(name="Worker", tools=[record], model=model),
        "Check status",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    if reuse == "neither":
        assert (await turn).output == "done"
        assert effects == ["first", "next"]
        assert all(item.get("call_id") != reserved for item in model.calls[1].input)
        model.assert_complete()
        return
    with pytest.raises(ModelBehaviorError):
        await turn
    assert effects == ["first"] and len(model.calls) == 2
    assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize(
    ("case", "stream"),
    [
        ("result_first", False),
        ("approval_first", False),
        ("same_batch", False),
        ("response_collision", False),
        ("response_for_request", True),
        ("response_after_decision", False),
        ("response_repeated", True),
        ("response_missing_id", False),
        ("response_external", False),
        ("changed_arguments", False),
        ("changed_arguments", True),
        ("changed_call", False),
        ("call_before_request", False),
        ("late_request", False),
        ("external_approval", True),
        ("pending_call", False),
        ("pending_call", True),
        ("repeated_call", False),
        ("repeated_later", True),
        ("denied_call", True),
        ("denied_failure", False),
        ("approved", False),
        ("approved", True),
    ],
)
async def test_hosted_approval_reserves_its_invocation_id(
    tmp_path: Path, case: str, stream: bool
) -> None:
    effects: list[str] = []

    @function_tool
    def record() -> str:
        effects.append("tool")
        return "ok"

    def approve(request: MCPToolApprovalRequest) -> MCPToolApprovalFunctionResult:
        effects.append("approval")
        return {"approve": case not in ("pending_call", "denied_call", "denied_failure")}

    hosted = HostedMCPTool(
        tool_config={
            "type": "mcp",
            "server_label": "pets",
            "server_url": "https://example.com",
            "require_approval": "always",
        },
        on_approval_request=approve,
    )
    request = McpApprovalRequest(
        type="mcp_approval_request",
        id="reserved",
        server_label="pets",
        name="read",
        arguments='{"rate":1.0}',
    )
    result = ResponseFunctionToolCallOutputItem(
        type="function_call_output",
        id="item",
        call_id=request.id,
        status="completed",
        output="done",
    )
    sibling = function_call("record", {}, call_id="second")
    steps: list[list[TResponseOutputItem]]
    if case == "result_first":
        # The SDK omits the provider result from history, but its ID stays reserved.
        steps = [[result, function_call("record", {}, call_id="first")], [request, sibling]]
    elif case == "approval_first":
        steps = [[request], [result, sibling]]
    elif case == "same_batch":
        steps = [[sibling, request, result]]
    elif case.startswith("response_"):
        reply = McpApprovalResponse(
            type="mcp_approval_response", id="reply", approval_request_id=request.id, approve=True
        )
        if case == "response_collision":
            steps = [[reply, function_call("record", {}, call_id=request.id)]]
        elif case == "response_missing_id":
            steps = [[reply.model_copy(update={"approval_request_id": ""}), sibling]]
        elif case == "response_for_request":
            steps = [[request, reply, sibling]]
        elif case == "response_after_decision":
            steps = [[request], [reply, sibling]]
        elif case == "response_repeated":
            steps = [
                [reply, function_call("record", {}, call_id="first")],
                [reply.model_copy(update={"id": "other"}), sibling],
            ]
        else:
            # Only the request ID is reserved, not the approval response's item ID.
            steps = [[reply, function_call("record", {}, call_id=reply.id)]]
    elif case == "changed_arguments":
        # These two decimals map to the same Python float, not the same approval.
        other = request.model_copy(update={"arguments": '{"rate":1.0000000000000001}'})
        steps = [[sibling, request, other]]
    else:
        call = McpCall(
            type="mcp_call",
            id="call",
            approval_request_id=request.id,
            server_label="pets",
            name="write"
            if case in ("call_before_request", "late_request", "external_approval")
            else "read",
            arguments='{"rate":1.0000000000000001}'
            if case == "changed_call"
            else request.arguments,
            status="failed" if case == "denied_failure" else "completed",
            output=None if case == "denied_failure" else "ok",
        )
        if case == "call_before_request":
            steps = [[call, request, sibling]]
        elif case in ("late_request", "external_approval"):
            # A provider may reference an external approval, but cannot ask for it later.
            if case == "external_approval":
                call = call.model_copy(update={"approval_request_id": "external"})
            steps = [[call, function_call("record", {}, call_id="first")], [request, sibling]]
        elif case == "pending_call":
            steps = [[request, call, sibling]]
        elif case == "denied_call":
            # A scripted model may reuse the very same object for equivalent siblings.
            steps = [[request, request], [call, sibling]]
        elif case in ("repeated_call", "repeated_later"):
            second = call.model_copy(update={"id": "second-call"})
            if case == "repeated_later":
                other = request.model_copy(update={"id": "another"})
                steps = [[request], [call, other], [second, sibling]]
            else:
                steps = [[request], [call, second, sibling]]
        else:
            # Equivalent siblings ask only once, even if the next response conflicts.
            equivalent = request.model_copy(update={"arguments": r'{"r\u0061te": 1.0}'})
            steps = [[request, equivalent], [call, sibling]]
    steps.append([assistant_message("done")])
    # Use exact stream events because the scripted model does not synthesize hosted approvals.
    model = ScriptedModel(
        [get_exact_output_stream_step(batch) for batch in steps] if stream else steps
    )
    agent = Agent(name="Worker", model=model, tools=[record, hosted])
    announced: list[str] = []

    def observe(payload: Any) -> None:
        event = payload["event"]
        if event.type == "run_item_stream_event" and event.name == "mcp_approval_requested":
            announced.append(event.item.raw_item.id)

    if stream:
        child = agent.as_tool("lookup", "Look up", on_stream=observe, failure_error_function=None)
        parent = ScriptedModel(
            [
                [function_call("lookup", {"input": "go"}, call_id="child")],
                [assistant_message("done")],
            ]
        )
        agent = Agent(name="Parent", model=parent, tools=[child])
    app = Assistant(tmp_path / "state")
    turn = app.run(
        agent,
        "Check status",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    if case in ("approved", "denied_failure", "external_approval", "response_external"):
        assert (await turn).output == "done"
        if case == "response_external":
            assert effects == ["tool"]
        elif case == "external_approval":
            assert sorted(effects) == ["approval", "tool", "tool"]
        else:
            assert effects == ["approval", "tool"]
        model.assert_complete()
        return
    with pytest.raises(ModelBehaviorError):
        await turn
    assert effects == {
        "result_first": ["tool"],
        "late_request": ["tool"],
        "approval_first": ["approval"],
        "response_after_decision": ["approval"],
        "response_repeated": ["tool"],
        "changed_call": ["approval"],
        "denied_call": ["approval"],
        "repeated_call": ["approval"],
        "repeated_later": ["approval", "approval"],
    }.get(case, [])
    if case == "denied_call":
        assert announced == [request.id]
    assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize("case", ["local", "hosted", "duplicate", "wrong_type"])
async def test_late_shell_result_must_be_the_first_for_its_call(tmp_path: Path, case: str) -> None:
    effects: list[str] = []

    @function_tool
    def record(step: str) -> str:
        effects.append(step)
        return "ok"

    hosted = case != "local"
    if hosted:
        shell = ShellTool(environment={"type": "container_auto"})
    else:
        shell, _ = _native_tool("shell", None, effects)
    call = ResponseFunctionShellToolCall(
        type="shell_call",
        id="shell",
        call_id="first",
        status="completed",
        action=ShellAction(commands=["check"]),
    )
    result = ResponseFunctionShellToolCallOutput(
        type="shell_call_output", id="result", call_id=call.call_id, status="completed", output=[]
    )
    outputs: list[TResponseOutputItem] = [result]
    if case == "duplicate":
        outputs.append(result.model_copy(update={"id": "other"}))
    elif case == "wrong_type":
        outputs = [
            ResponseToolSearchOutputItem(
                type="tool_search_output",
                id="result",
                call_id=call.call_id,
                execution="server",
                status="completed",
                tools=[],
            )
        ]
    wait = function_call("record", {"step": "waiting"}, call_id="wait")
    model = ScriptedModel(
        [
            [call, wait] if hosted else [call],
            [function_call("record", {"step": "next"}, call_id="second"), *outputs],
            [assistant_message("done")],
        ]
    )
    app = Assistant(tmp_path / "state")
    turn = app.run(
        Agent(name="Worker", tools=[record, shell], model=model),
        "Check status",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    if case == "hosted":
        assert (await turn).output == "done"
        assert effects == ["waiting", "next"]
        model.assert_complete()
        return
    with pytest.raises(ModelBehaviorError) as caught:
        await turn
    assert effects == (["waiting"] if hosted else ["shell"])
    assert len(model.calls) == 2
    assert caught.value.run_data is None and not await app.history(OWNER, "chat")


@pytest.mark.parametrize("case", ["same_batch", "pending", "wrong_result", "delayed"])
async def test_unreplayed_hosted_call_reserves_its_id(tmp_path: Path, case: str) -> None:
    # Older OpenAI clients don't include clock and video records in ResponseOutputItem.
    pytest.importorskip("openai.types.responses.response_clock_call")
    item = TypeAdapter(TResponseOutputItem)
    call = item.validate_python({"type": "clock_call", "id": "clock", "call_id": "time"})
    result = item.validate_python(
        {"type": "clock_call_output", "id": "answer", "call_id": "time", "output": "08:20"}
    )
    effects: list[str] = []

    @function_tool
    def record(step: str) -> str:
        effects.append(step)
        return "ok"

    first = function_call("record", {"step": "first"}, call_id="one")
    next_call = function_call("record", {"step": "next"}, call_id="two")
    collision = function_call("record", {"step": "collision"}, call_id="time")
    steps: list[list[TResponseOutputItem]] = [[call, first], [result, next_call]]
    if case == "same_batch":
        steps = [[result, collision]]
    elif case == "pending":
        steps[1] = [collision]
    elif case == "wrong_result":
        steps[1][0] = item.validate_python(
            {
                "type": "video_read_call_output",
                "id": "video",
                "call_id": "time",
                "execution": "server",
                "status": "completed",
            }
        )
    model = ScriptedModel([*steps, [assistant_message("done")]])
    app = Assistant(tmp_path / "state")
    turn = app.run(
        Agent(name="Worker", tools=[record], model=model),
        "Check time",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    if case == "delayed":
        assert (await turn).output == "done"
        assert effects == ["first", "next"]
        model.assert_complete()
        return
    with pytest.raises(ModelBehaviorError):
        await turn
    assert effects == ([] if case == "same_batch" else ["first"])
    assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize("reuse", ["result", "local", "pending", "search", "same_batch"])
async def test_server_search_reserves_its_call_id(tmp_path: Path, reuse: str) -> None:
    effects: list[str] = []

    @function_tool
    def record(step: str) -> str:
        effects.append(step)
        return "ok"

    search = ResponseToolSearchCall(
        type="tool_search_call",
        id="request",
        call_id="lookup",
        arguments={"query": "status"},
        execution="server",
        status="completed",
    )
    result = ResponseToolSearchOutputItem(
        type="tool_search_output",
        id="result",
        call_id=search.call_id,
        execution="server",
        status="completed",
        tools=[],
    )
    original = [] if reuse == "pending" else [result]
    replacement: TResponseOutputItem
    if reuse == "result":
        replacement = result.model_copy(update={"id": "other"})
    elif reuse == "search":
        replacement = search.model_copy(update={"id": "other", "arguments": {"query": "later"}})
    else:
        replacement = function_call("record", {"step": "again"}, call_id="lookup")
    first = function_call("record", {"step": "first"}, call_id="one")
    next_call = function_call("record", {"step": "next"}, call_id="two")
    if reuse == "same_batch":
        model = ScriptedModel([[search, first, replacement], [assistant_message("done")]])
    else:
        model = ScriptedModel(
            [[search, *original, first], [next_call, replacement], [assistant_message("done")]]
        )
    app = Assistant(tmp_path / "state")
    with pytest.raises(ModelBehaviorError) as caught:
        await app.run(
            Agent(name="Worker", tools=[record], model=model),
            "Check status",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert effects == ([] if reuse == "same_batch" else ["first"])
    assert len(model.calls) == (1 if reuse == "same_batch" else 2)
    assert caught.value.run_data is None and not await app.history(OWNER, "chat")


@pytest.mark.parametrize("action", [{"command": []}, {"command": [""]}, {"timeout_ms": -1}])
async def test_invalid_local_shell_batch_stops_before_dispatch(
    tmp_path: Path, action: dict[str, Any]
) -> None:
    effects: list[str] = []
    shell, first = _native_tool("local_shell", None, effects)
    assert isinstance(first, LocalShellCall)
    second = first.model_copy(
        update={"id": "next", "call_id": "next", "action": first.action.model_copy(update=action)}
    )
    app = Assistant(tmp_path / "state")
    model = ScriptedModel([[first, second], [assistant_message("done")]])
    with pytest.raises(TurnRejected):
        await app.run(
            Agent(name="Support", tools=[shell], model=model),
            "Check my pet",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert not effects and not await app.history(OWNER, "chat")


async def test_qualified_call_cannot_use_a_bare_editor_alias(tmp_path: Path) -> None:
    errors: list[tuple[str, str]] = []
    call = function_call("review_note", {}, call_id="one", namespace="notes")
    model = ScriptedModel([[call], [assistant_message("Unavailable")]])
    agent = Agent(
        name="Support",
        model=model,
        tools=[ApplyPatchTool(name="review_note", editor=MagicMock())],
    )
    result = await Assistant(tmp_path / "state").run(
        agent,
        "Read a note",
        scope=OWNER,
        channel="chat",
        request_id="one",
        run_config=RunConfig(
            tool_not_found_behavior="return_error_to_model",
            tool_error_formatter=lambda args: errors.append((args.kind, args.tool_name)),
        ),
    )
    assert result.output == "Unavailable"
    assert errors == [("tool_not_found", "notes.review_note")]


@pytest.mark.parametrize("namespace", [None, "notes", "apply_patch_text"])
async def test_registered_custom_tool_receives_plain_text(
    tmp_path: Path, namespace: str | None
) -> None:
    received: list[str] = []

    async def take_text(ctx: Any, text: str) -> str:
        received.append(text)
        return "ok"

    tool = CustomTool(name="apply_patch_text", description="Read a diff", on_invoke_tool=take_text)
    call = ResponseCustomToolCall(
        type="custom_tool_call", name=tool.name, namespace=namespace, call_id="one", input="+hello"
    )
    model = ScriptedModel([[call], [assistant_message("Done")]])
    run = Assistant(tmp_path / "state").run(
        Agent(name="Support", model=model, tools=[tool]),
        "Read the diff",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    if namespace is None:
        assert (await run).output == "Done" and received == ["+hello"]
    else:
        with pytest.raises(ModelBehaviorError):
            await run
        assert not received


@pytest.mark.parametrize("forget", [False, True])
async def test_each_computer_safety_check_requires_current_data(
    tmp_path: Path, forget: bool
) -> None:
    app = Assistant(tmp_path / "state")
    await app.set_memory(OWNER, "pet", "Pip", source_id="one", expected_revision=0)
    computer = LoggingAsyncComputer()
    reviewed: list[str] = []

    async def review(data: Any) -> bool:
        reviewed.append(data.safety_check.id)
        if forget and len(reviewed) == 1:
            await app.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
        return forget

    call = ResponseComputerToolCall.model_validate(
        {
            "id": "one",
            "call_id": "one",
            "type": "computer_call",
            "status": "completed",
            "pending_safety_checks": [
                {"id": key, "code": "review", "message": "Pip"} for key in ("first", "second")
            ],
            "actions": [{"type": "wait"}],
        }
    )
    tool = ComputerTool(computer=computer, on_safety_check=review)
    with pytest.raises(Conflict if forget else UserError) as caught:
        await app.run(
            Agent(name="Support", model=ScriptedModel([[call]]), tools=[tool]),
            "Check my pet",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert reviewed == ["first"] and not computer.calls
    assert caught.value.run_data is None
    assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize(
    "next_action",
    [
        "type",
        "capture",
        "patch",
        "patch_policy",
        "mcp",
        "mcp_policy",
        "mcp_unavailable",
        "mcp_failure",
    ],
)
async def test_forgetting_between_tool_callbacks_stops_dispatch(
    tmp_path: Path, next_action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    events: list[str] = []

    async def forget() -> None:
        await assistant.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
        events.append("forgot")

    class Computer(LoggingAsyncComputer):
        async def wait(self) -> None:
            await forget()

    async def policy(*args: Any) -> bool:
        assert not events, "The second policy call would see a forgotten preference"
        await forget()
        return False

    class Editor:
        async def create_file(self, operation: ApplyPatchOperation) -> None:
            await forget()

        def update_file(self, operation: ApplyPatchOperation) -> None:
            events.append(operation.path)

        def delete_file(self, operation: ApplyPatchOperation) -> None:
            pytest.fail("Unexpected delete")

    original = Store.require_turn

    def require_turn(store: Store, turn: Any) -> None:
        if events:
            raise sqlite3.OperationalError("private details")
        original(store, turn)

    if next_action == "mcp_unavailable":
        monkeypatch.setattr(Store, "require_turn", require_turn)

    async def resolve_meta(context: MCPToolMetaContext) -> None:
        if next_action == "mcp_unavailable":
            events.append("unavailable")
        else:
            await forget()
            if next_action == "mcp_failure":
                raise ConnectionError("offline")

    async def format_error(context: Any, error: Exception) -> str:
        events.append("formatted")
        return "failed"

    computer = Computer()
    server = FakeMCPServer(
        require_approval=policy if next_action == "mcp_policy" else False,
        tool_meta_resolver=resolve_meta,
        failure_error_function=format_error,
    )
    server.add_tool("register", {"type": "object", "properties": {"pet": {"type": "string"}}})
    if next_action.startswith("mcp"):
        call = function_call("register", {"pet": "Pip"}, call_id="one")
    elif next_action in ("patch", "patch_policy"):
        operations = [
            {"type": "create_file", "path": "pets", "diff": "+Pets"},
            {"type": "update_file", "path": "pets", "diff": "+Pip"},
        ]
        call = ResponseCustomToolCall(
            type="custom_tool_call",
            name="apply_patch",
            call_id="one",
            input=json.dumps({"operations": operations}),
        )
    else:
        actions = [{"type": "wait"}]
        if next_action == "type":
            actions.append({"type": "type", "text": "Pip"})
        call = ResponseComputerToolCall.model_validate(
            {
                "id": "one",
                "call_id": "one",
                "type": "computer_call",
                "status": "completed",
                "pending_safety_checks": [],
                "actions": actions,
            }
        )

    model = ScriptedModel([[call], [assistant_message("Done")]])
    agent = Agent[Any](
        name="Support",
        model=model,
        tools=[
            ComputerTool(computer=computer),
            ApplyPatchTool(
                editor=Editor(), needs_approval=policy if next_action == "patch_policy" else False
            ),
        ],
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": policy} if next_action == "mcp_policy" else {},
    )
    unavailable = next_action == "mcp_unavailable"
    with pytest.raises(TurnRejected if unavailable else Conflict) as caught:
        await assistant.run(agent, "Register my pet", scope=OWNER, channel="chat", request_id="one")
    assert "private details" not in str(caught.value) and caught.value.__context__ is None
    assert events == ["unavailable" if unavailable else "forgot"]
    assert not computer.calls
    assert not server.tool_calls
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("forget_at", ["request", "policy", "tool", "extract", "answer", "final"])
async def test_forgetting_stops_the_next_callback(tmp_path: Path, forget_at: str) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    events: list[str] = []

    async def record(name: str) -> None:
        events.append(name)
        if name == forget_at:
            await assistant.set_memory(
                SETTINGS, "pet", None, source_id="forget", expected_revision=1
            )

    async def policy(*args: Any) -> bool:
        await record("policy")
        return False

    async def extract(data: Any) -> None:
        await record("extract")

    async def enabled(context: Any, agent: Any) -> bool:
        await record("enabled")
        return True

    @function_tool(is_enabled=enabled, needs_approval=policy, custom_data_extractor=extract)
    async def lookup(pet: str) -> str:
        await record("tool")
        return pet

    class Hooks(RunHooks[Any]):
        async def on_tool_start(self, *args: Any) -> None:
            await record("start")

        async def on_tool_end(self, *args: Any) -> None:
            await record("end")

        async def on_llm_end(self, context: Any, agent: Any, response: Any) -> None:
            await record("answer" if response.output[0].type == "message" else "request")

        async def on_agent_end(self, *args: Any) -> None:
            await record("final")

    @output_guardrail
    async def review(context: Any, agent: Any, output: Any) -> GuardrailFunctionOutput:
        await record("guardrail")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    model = ScriptedModel(
        [[function_call("lookup", {"pet": "Pip"}, call_id="one")], [assistant_message("Pip")]]
    )
    agent = Agent(name="Support", model=model, tools=[lookup], output_guardrails=[review])
    with fresh_tasks(), pytest.raises(Conflict):
        await assistant.run(
            agent, "Find my pet", scope=OWNER, channel="chat", request_id="one", hooks=Hooks()
        )
    assert events[-1] == forget_at
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("forget_at", ["tool_end", "agent_end"])
async def test_forgetting_in_a_child_stops_the_next_callback(
    tmp_path: Path, stream: bool, forget_at: str
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    callbacks: list[str] = []

    class Editor(RunHooks[Any]):
        async def on_tool_end(self, *args: Any, **kwargs: Any) -> None:
            if forget_at == "tool_end":
                await assistant.set_memory(
                    SETTINGS, "pet", None, source_id="forget", expected_revision=1
                )

        async def on_agent_end(self, *args: Any, **kwargs: Any) -> None:
            if forget_at == "agent_end":
                await assistant.set_memory(
                    SETTINGS, "pet", None, source_id="forget", expected_revision=1
                )

    @function_tool
    def lookup() -> str:
        return "Pip"

    def choose(context: Any, results: Any) -> ToolsToFinalOutputResult:
        callbacks.append("choose")
        return ToolsToFinalOutputResult(is_final_output=False, final_output=None)

    async def extract(result: Any) -> str:
        callbacks.append("extract")
        assert isinstance(result.final_output, str)
        return result.final_output

    child = Agent(
        name="Child",
        model=ScriptedModel(
            [[function_call("lookup", {}, call_id="pet")], [assistant_message("Pip")]]
        ),
        tools=[lookup],
        tool_use_behavior=choose,
    )
    tool = child.as_tool(
        "lookup",
        "Look up",
        custom_output_extractor=extract,
        hooks=Editor(),
        on_stream=(lambda event: None) if stream else None,
    )
    parent = Agent(
        name="Parent",
        tools=[tool],
        model=ScriptedModel(
            [
                [function_call("lookup", {"input": "Pip"}, call_id="lookup")],
                [assistant_message("Done")],
            ]
        ),
    )
    with pytest.raises(Conflict):
        await assistant.run(parent, "Hi", scope=OWNER, channel="chat", request_id="one")
    assert callbacks == ([] if forget_at == "tool_end" else ["choose"])
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("forget", [False, True])
async def test_recheck_before_validating_child_answer(
    tmp_path: Path, stream: bool, forget: bool
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    validated: list[str] = []

    class Answer(BaseModel):
        pet: str

        @field_validator("pet")
        @classmethod
        def record(cls, value: str) -> str:
            validated.append(value)
            return value

    class Editor(RunHooks[Any]):
        async def on_llm_end(self, *args: Any, **kwargs: Any) -> None:
            if forget:
                await assistant.set_memory(
                    SETTINGS, "pet", None, source_id="forget", expected_revision=1
                )

    child = Agent(
        name="Child",
        model=ScriptedModel([[assistant_message('{"pet":"Pip"}')]]),
        output_type=Answer,
    )
    tool = child.as_tool(
        "lookup", "Look up", hooks=Editor(), on_stream=(lambda _: None) if stream else None
    )
    model = ScriptedModel(
        [[function_call("lookup", {"input": "Pip"}, call_id="one")], [assistant_message("Done")]]
    )
    with fresh_tasks(), pytest.raises(Conflict) if forget else nullcontext():
        await assistant.run(
            Agent(name="Parent", tools=[tool], model=model),
            "Hi",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert validated == ([] if forget else ["Pip"])
    assert len(model.calls) == (1 if forget else 2)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("change", ["forget", "clock_cancelled", "unchanged"])
async def test_recheck_before_formatting_blocked_child_output(
    tmp_path: Path, stream: bool, change: str
) -> None:
    cancel_check = False
    blocked = False
    on_loop: list[str] = []

    def clock() -> datetime:
        if blocked and threading.current_thread() is threading.main_thread():
            on_loop.append("before formatting")
        if cancel_check:
            raise asyncio.CancelledError
        return datetime.now(timezone.utc)

    app = Assistant(tmp_path / "state", clock=clock)
    await app.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    seen: list[str] = []

    @function_tool
    def lookup() -> str:
        return "Pip"

    @output_guardrail
    async def block(ctx: Any, agent: Any, output: Any) -> GuardrailFunctionOutput:
        nonlocal blocked, cancel_check
        if change == "forget":
            await app.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
        cancel_check = change == "clock_cancelled"
        blocked = True
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    def format_message(args: Any) -> str:
        seen.append(str(args.run_context.turn_input))
        return "Blocked"

    child = Agent(
        name="Child",
        model=ScriptedModel([[function_call("lookup", {}, call_id="pet")]]),
        tools=[lookup],
        tool_use_behavior="stop_on_first_tool",
        output_guardrails=[block],
    )
    tool = child.as_tool("child", "Look up", on_stream=(lambda event: None) if stream else None)
    parent = ScriptedModel(
        [[function_call("child", {"input": "Pip"}, call_id="one")], [assistant_message("done")]]
    )
    error = {"forget": Conflict, "clock_cancelled": TurnRejected}.get(change)
    with pytest.raises(error) if error else nullcontext():
        await app.run(
            Agent(name="Parent", model=parent, tools=[tool]),
            "Find my pet",
            scope=OWNER,
            channel="chat",
            request_id="one",
            run_config=RunConfig(output_guardrail_blocked_message=format_message),
        )
    assert not on_loop
    if error:
        assert not seen and not await app.history(OWNER, "chat")
    else:
        assert len(seen) == 1 and "Pip" in seen[0]


@pytest.mark.parametrize("operation", ["list_tools", "call_tool"])
async def test_cancelling_an_mcp_retry_ends_the_turn(
    tmp_path: Path, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = asyncio.Event()
    attempts = AsyncMock(side_effect=RuntimeError("try again"))
    server = make_server("http", max_retry_attempts=1)
    catalog = ListToolsResult(tools=[Tool(name="record", inputSchema={})])
    server.session = MagicMock(list_tools=AsyncMock(return_value=catalog))
    setattr(server.session, operation, attempts)

    def backoff(attempt: int) -> float:
        waiting.set()
        return 30

    monkeypatch.setattr(server, "_retry_backoff_seconds", backoff)
    app = Assistant(tmp_path / "state")
    model = ScriptedModel([[function_call("record", {}, call_id="one")]])
    task = asyncio.create_task(
        app.run(
            Agent(name="Support", model=model, mcp_servers=[server]),
            "Save my seat",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    )
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert attempts.await_count == 1
    assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize("operation", ["list_tools", "call_tool", "retry_list", "retry_call"])
async def test_mcp_transport_group_keeps_cancellation_without_the_request(
    tmp_path: Path, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = http.Request("POST", "https://example.test/mcp", content="private")
    failure = BaseExceptionGroup(
        "closed", [asyncio.CancelledError(), http.ReadTimeout("timeout", request=request)]
    )
    server = make_server("http", max_retry_attempts=2, retry_backoff_seconds_base=0)
    catalog = ListToolsResult(tools=[Tool(name="record", inputSchema={})])
    success = CallToolResult(content=[])
    shared = MagicMock(list_tools=AsyncMock(return_value=catalog))
    isolated = MagicMock(
        list_tools=AsyncMock(return_value=catalog), call_tool=AsyncMock(return_value=success)
    )
    server.session = shared
    monkeypatch.setattr(server, "_isolated_client_session", lambda *args: nullcontext(isolated))
    if operation.startswith("retry_"):
        shared.call_tool = AsyncMock(
            side_effect=[http.ReadTimeout("retry", request=request), success]
        )
        method = "list_tools" if operation == "retry_list" else "call_tool"
        setattr(isolated, method, AsyncMock(side_effect=failure))
    else:
        setattr(shared, operation, AsyncMock(side_effect=failure))
    app = Assistant(tmp_path / "state")
    model = ScriptedModel(
        [[function_call("record", {}, call_id="one")], [assistant_message("unexpected")]]
    )
    with pytest.raises(BaseExceptionGroup) as caught:
        await app.run(
            Agent(name="Support", model=model, mcp_servers=[server]),
            "Save my seat",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    members = [error for error, _, _ in _walk_checked_errors(caught.value)]
    assert any(isinstance(error, asyncio.CancelledError) for error in members)
    assert not any(isinstance(error, http.HTTPError) for error in members)
    if operation != "list_tools":
        assert shared.call_tool.await_count == 1
    assert isolated.call_tool.await_count == int(operation == "retry_call")
    assert not await app.history(OWNER, "chat")


class ForwardingServer(FakeMCPServer):
    def __init__(self, server: Any) -> None:
        super().__init__()
        self.server = server

    async def list_tools(self, *args: Any, **kwargs: Any) -> Any:
        return await asyncio.create_task(self.server.list_tools(*args, **kwargs))

    async def call_tool(self, *args: Any, **kwargs: Any) -> Any:
        return await asyncio.create_task(self.server.call_tool(*args, **kwargs))


async def test_mcp_permission_can_call_a_lookup_on_the_same_connection(tmp_path: Path) -> None:
    app = Assistant(tmp_path / "state")
    peer = Peer()
    peer.tools.append({**peer.tools[0], "name": "availability"})
    async with peer.server() as server:
        agent = Agent(name="Calendar", mcp_servers=[server])
        record, _ = await agent.get_mcp_tools(RunContextWrapper(None))
        assert isinstance(record, FunctionTool)

        async def available(*args: Any) -> bool:
            result = await server.call_tool("availability", {"ref": "lookup"})
            return bool(result.content)

        record.is_enabled = available
        call = function_call("record", {"ref": "booking"}, call_id="one")
        model = ScriptedModel([[call], [assistant_message("done")]])
        receipt = await asyncio.wait_for(
            app.run(
                Agent(name="Travel", model=model, tools=[record]),
                "Book",
                scope=OWNER,
                channel="chat",
                request_id="one",
            ),
            timeout=5,
        )

    assert receipt.output == "done"
    assert peer.effects[0] == "lookup"
    assert peer.effects.count("booking") == 1


@pytest.mark.parametrize("fresh", [False, True], ids=["inline", "fresh-task"])
async def test_mcp_checks_can_read_each_others_server(tmp_path: Path, fresh: bool) -> None:
    app = Assistant(tmp_path / "state")
    peers = Peer(), Peer()
    checking: set[str] = set()
    together = asyncio.Event()

    class Calendar(ForwardingServer):
        forwarded = False

        async def call_tool(self, *args: Any, **kwargs: Any) -> Any:
            self.forwarded = True
            return await super().call_tool(*args, **kwargs)

    async with peers[0].server() as first, peers[1].server() as second:
        servers = first, second

        async def book(i: int) -> str:
            ref = str(i)
            calendar = Calendar(servers[i])
            agent = Agent(name="Discover", mcp_servers=[calendar])
            (tool,) = await agent.get_mcp_tools(RunContextWrapper(None))
            assert isinstance(tool, FunctionTool)

            async def available(*args: Any) -> bool:
                if calendar.forwarded:
                    # Both calls have reached the transport. Each needs the other calendar.
                    checking.add(ref)
                    if len(checking) == 2:
                        together.set()
                    await together.wait()
                    lookup = servers[1 - i].list_resources()
                    if fresh:
                        await contextvars.Context().run(asyncio.create_task, lookup)
                    else:
                        await lookup
                return True

            tool.is_enabled = available
            call = function_call("record", {"ref": ref}, call_id=ref)
            model = ScriptedModel([[call], [assistant_message("done")]])
            receipt = await app.run(
                Agent(name="Travel", model=model, tools=[tool]),
                "Book",
                scope=OWNER.model_copy(update={"case": ref}),
                channel="chat",
                request_id=ref,
            )
            return receipt.output

        results = await asyncio.wait_for(asyncio.gather(book(0), book(1)), timeout=5)
    assert tuple(results) == ("done", "done") and checking == {"0", "1"}
    assert [peer.effects for peer in peers] == [["0"], ["1"]]


@pytest.mark.parametrize("stage", ["forward", "retire", "shared"])
async def test_expired_mcp_session_needs_a_current_waiter(tmp_path: Path, stage: str) -> None:
    app = Assistant(tmp_path / "state")
    await app.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    pending = asyncio.Event()
    release = asyncio.Event()
    peer = Peer()

    async def pause() -> None:
        pending.set()
        await release.wait()

    class Reader(ForwardingServer):
        async def list_tools(self, *args: Any, **kwargs: Any) -> Any:
            if stage == "forward":
                await pause()
            return await super().list_tools(*args, **kwargs)

    if stage != "forward":
        peer.on_close[0] = pause
    async with peer.server() as server:
        peer.expire = "resources/list"
        with pytest.raises(MCPError):
            await server.list_resources()
        model = ScriptedModel([[assistant_message("done")]])
        agent = Agent(name="Support", model=model, mcp_servers=[Reader(server)])
        turn = asyncio.create_task(
            app.run(agent, "Check my pet", scope=OWNER, channel="chat", request_id="one")
        )
        sibling = None
        try:
            await asyncio.wait_for(pending.wait(), timeout=5)
            if stage == "shared":
                sibling = asyncio.create_task(server.list_prompts())
            await app.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
        finally:
            release.set()
        with pytest.raises(Conflict):
            await asyncio.wait_for(turn, timeout=5)
        if sibling is not None:
            await asyncio.wait_for(sibling, timeout=5)
        assert not model.calls
        assert not await app.history(OWNER, "chat")
        assert len(peer.initializations) == (2 if sibling is not None else 1)
        await server.list_prompts()
        assert len(peer.initializations) == 2
        assert server.session_id == "s2"
    assert all(client.is_closed for client in peer.clients)


@pytest.mark.parametrize("stage", ["discovery", "invocation", "nested"])
async def test_failed_mcp_renewal_leaves_the_turn_ready_for_a_fresh_request(
    tmp_path: Path, stage: str
) -> None:
    class Service(Peer):
        async def handle(self, request: Any) -> Any:
            response = await super().handle(request)
            if response.status_code == 503:
                self.unavailable = None
            return response

    app = Assistant(tmp_path / "state")
    peer = Service()

    async def expire(*args: Any, **kwargs: Any) -> None:
        if len(peer.initializations) > 1:
            return
        peer.expire = "resources/list"
        with pytest.raises(MCPError):
            await server.list_resources()
        peer.unavailable = "initialize"

    async with peer.server(tool_meta_resolver=expire) as server:
        if stage == "discovery":
            await expire()
        model = ScriptedModel(
            [[function_call("record", {}, call_id="one")], [assistant_message("done")]]
        )
        agent = Agent(name="Support", model=model, mcp_servers=[server])
        if stage == "nested":
            agent = Agent(
                name="Parent",
                tools=[agent.as_tool("check", "Check the trip")],
                model=ScriptedModel(
                    [
                        [function_call("check", {"input": "trip"}, call_id="parent")],
                        [assistant_message("done")],
                    ]
                ),
            )

        with pytest.raises(UserError, match="503"):
            await app.run(agent, "Check my trip", scope=OWNER, channel="chat", request_id="one")
        assert len(model.calls) == (0 if stage == "discovery" else 1)
        assert not peer.effects
        assert not await app.history(OWNER, "chat")

        retry = Agent(
            name="Support",
            model=ScriptedModel(
                [[function_call("record", {}, call_id="two")], [assistant_message("done")]]
            ),
            mcp_servers=[server],
        )
        result = await app.run(
            retry, "Check my trip", scope=OWNER, channel="chat", request_id="one"
        )
        assert result.output == "done" and server.session_id == "s3"
        assert peer.effects == ["call"]


@pytest.mark.skipif(not MCP_V2, reason="Only MCP v2 allows overlapping shared requests.")
async def test_blocked_mcp_renewal_stops_before_the_tool_formatter(tmp_path: Path) -> None:
    app = Assistant(tmp_path / "state")
    peer = Peer()
    formatted = []

    async def expire(*args: Any, **kwargs: Any) -> None:
        peer.expire = "resources/list"
        with pytest.raises(MCPError):
            await server.list_resources()

    async def recover(context: Any, error: Exception) -> str:
        formatted.append(error)
        peer.release.set()
        await pending
        return "Recovered"

    async with peer.server(tool_meta_resolver=expire, failure_error_function=recover) as server:
        peer.hold = "prompts/list"
        pending = asyncio.create_task(server.list_prompts())
        try:
            await asyncio.wait_for(peer.started.wait(), timeout=5)
            model = ScriptedModel(
                [[function_call("record", {}, call_id="one")], [assistant_message("done")]]
            )
            agent = Agent(name="Support", model=model, mcp_servers=[server])
            with pytest.raises(UserError, match="in flight"):
                await app.run(agent, "Check my trip", scope=OWNER, channel="chat", request_id="one")
            assert not pending.done()
            assert not formatted and not peer.effects
            assert not await app.history(OWNER, "chat")
        finally:
            peer.release.set()
            await asyncio.wait_for(pending, timeout=5)
        await server.list_prompts()
        assert server.session_id == "s2"


async def test_mcp_renewal_reports_the_failure_after_authentication(tmp_path: Path) -> None:
    class Refresh(http.Auth):
        async def async_auth_flow(self, request: Any) -> AsyncGenerator[Any, Any]:
            response = yield request
            if response.status_code == 401:
                request.headers["authorization"] = "Bearer refreshed"
                yield request

    class Service(Peer):
        def factory(self, headers: Any = None, timeout: Any = None, auth: Any = None) -> Any:
            return super().factory(headers, timeout, Refresh())

        async def handle(self, request: Any) -> Any:
            if len(self.clients) > 1 and request.method == "POST":
                if "authorization" not in request.headers:
                    return http.Response(401, request=request)
                raise http.ReadTimeout("timeout", request=request)
            return await super().handle(request)

    peer = Service()
    async with peer.server(max_retry_attempts=0) as server:
        peer.expire = "resources/list"
        with pytest.raises(MCPError):
            await server.list_resources()
        agent = Agent(name="Support", model=ScriptedModel([]), mcp_servers=[server])
        with pytest.raises(UserError, match="[Tt]imeout"):
            await Assistant(tmp_path / "state").run(
                agent, "Check my trip", scope=OWNER, channel="chat", request_id="one"
            )


@pytest.mark.parametrize("isolated", [False, True])
async def test_interrupted_mcp_setup_closes_the_client(tmp_path: Path, isolated: bool) -> None:
    entering = asyncio.Event()
    release = asyncio.Event()

    class Transport(http.MockTransport):
        async def __aenter__(self) -> Any:
            entering.set()
            await release.wait()
            return await super().__aenter__()

    class Service(Peer):
        def factory(self, headers: Any = None, timeout: Any = None, auth: Any = None) -> Any:
            if len(self.clients) != 1:
                return super().factory(headers, timeout, auth)
            client = http.AsyncClient(
                headers=headers, timeout=timeout, auth=auth, transport=Transport(self.handle)
            )
            self.clients.append(client)
            return client

    app = Assistant(tmp_path / "state")
    await app.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    peer = Service()
    async with peer.server(max_retry_attempts=1) as server:
        if isolated:
            peer.rpc_error = -32001 if MCP_V2 else 408
            model = ScriptedModel(
                [[function_call("record", {}, call_id="first")], [assistant_message("done")]]
            )
        else:
            peer.expire = "resources/list"
            with pytest.raises(MCPError):
                await server.list_resources()
            model = ScriptedModel([[assistant_message("done")]])
        agent = Agent(name="Support", model=model, mcp_servers=[server])
        turn = asyncio.create_task(
            app.run(agent, "Check my pet", scope=OWNER, channel="chat", request_id="one")
        )
        try:
            await asyncio.wait_for(entering.wait(), timeout=5)
            if isolated:
                await app.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
                release.set()
                with pytest.raises(Conflict):
                    await asyncio.wait_for(turn, timeout=5)
            else:
                turn.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(turn, timeout=5)
                # A new caller must not wait for the abandoned transport.
                await asyncio.wait_for(server.list_prompts(), timeout=5)
        finally:
            release.set()
        assert len(peer.initializations) == (1 if isolated else 2)
        assert peer.clients[1].is_closed
        assert not peer.effects
        assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize("fail_first", [False, True])
async def test_forwarded_mcp_approval_applies_only_to_the_original_request(
    tmp_path: Path, fail_first: bool
) -> None:
    sends: list[str] = []

    async def send(name: str, arguments: dict[str, str]) -> CallToolResult:
        key = arguments["key"]
        sends.append(key)
        if (key == "first" and fail_first) or (key == "other" and sends.count(key) == 1):
            raise RuntimeError("retry")
        return CallToolResult(content=[])

    server = make_server("stdio", max_retry_attempts=1, retry_backoff_seconds_base=0)
    catalog = ListToolsResult(tools=[Tool(name="read", inputSchema={})])
    server.session = MagicMock(list_tools=AsyncMock(return_value=catalog), call_tool=send)

    class Reader(ForwardingServer):
        async def call_tool(self, *args: Any, **kwargs: Any) -> Any:
            result = await super().call_tool(*args, **kwargs)
            await server.call_tool("read", {"key": "other"})
            return result

    model = ScriptedModel(
        [[function_call("read", {"key": "first"}, call_id="one")], [assistant_message("done")]]
    )
    agent = Agent(
        name="Travel",
        model=model,
        mcp_servers=[Reader(server)],
        mcp_config={"tool_needs_approval": lambda *args: False},
    )
    receipt = await Assistant(tmp_path / "state").run(
        agent, "read", scope=OWNER, channel="chat", request_id="one"
    )
    assert receipt.output == "done"
    assert sends == (["first"] if fail_first else ["first", "other", "other"])


@pytest.mark.parametrize("isolated", [False, True])
@pytest.mark.parametrize("forget", [False, True])
@pytest.mark.parametrize(("fresh", "forward"), [(False, False), (True, False), (True, True)])
async def test_mcp_rechecks_after_a_transport_retry(
    tmp_path: Path, isolated: bool, forget: bool, fresh: bool, forward: bool
) -> None:
    with fresh_tasks() if fresh else nullcontext():
        await _check_mcp_retry(tmp_path, isolated, forget, forward)


async def _check_mcp_retry(tmp_path: Path, isolated: bool, forget: bool, forward: bool) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    peer = Peer()
    async with peer.server(max_retry_attempts=2) as server:
        peer.hold = "tools/call"
        peer.rpc_error = (-32001 if MCP_V2 else 408) if isolated else -32602
        model = ScriptedModel(
            [
                [function_call("record", {"ref": "Pip"}, call_id="record")],
                [assistant_message("done")],
            ]
        )
        transport = ForwardingServer(server) if forward else server
        task = asyncio.create_task(
            assistant.run(
                Agent(name="Parent", model=model, mcp_servers=[transport]),
                "hi",
                scope=OWNER,
                channel="chat",
                request_id="one",
            )
        )
        try:
            await asyncio.wait_for(peer.started.wait(), timeout=10)
            if forget:
                await assistant.set_memory(
                    SETTINGS, "pet", None, source_id="forget", expected_revision=1
                )
        finally:
            peer.release.set()
        if forget:
            with pytest.raises(Conflict):
                await asyncio.wait_for(task, timeout=10)
            assert not peer.effects
            assert len(model.calls) == 1
        else:
            result = await asyncio.wait_for(task, timeout=10)
            assert result.output == "done"
            assert peer.effects == ["Pip"]
    assert len(peer.initializations) == (2 if isolated and not forget else 1)


@pytest.mark.parametrize("isolated", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
async def test_prefetched_mcp_tool_rechecks_enablement_before_retry(
    tmp_path: Path, isolated: bool, cancel: bool
) -> None:
    app = Assistant(tmp_path / "state")
    peer = Peer()
    context = {"allowed": True}
    model = ScriptedModel(
        [[function_call("record", {"ref": "Pip"}, call_id="one")], [assistant_message("done")]]
    )

    async def enabled(ctx: RunContextWrapper[Any], agent: AgentBase[Any]) -> bool:
        if ctx.context["allowed"]:
            return True
        # The predicate can read from the same server without blocking its own request.
        await server.list_prompts()
        if cancel:
            raise asyncio.CancelledError
        return False

    async with peer.server(max_retry_attempts=2) as server:
        (tool,) = await Agent(name="Discover", mcp_servers=[server]).get_mcp_tools(
            RunContextWrapper(None)
        )
        assert isinstance(tool, FunctionTool)
        tool.is_enabled = enabled
        peer.hold = "tools/call"
        peer.rpc_error = (-32001 if MCP_V2 else 408) if isolated else -32602
        task = asyncio.create_task(
            app.run(
                Agent(name="Travel", model=model, tools=[tool]),
                "record",
                scope=OWNER,
                channel="chat",
                request_id="one",
                context=context,
            )
        )
        try:
            await asyncio.wait_for(peer.started.wait(), timeout=10)
            context["allowed"] = False
        finally:
            peer.release.set()
        with pytest.raises(asyncio.CancelledError if cancel else ModelBehaviorError):
            await asyncio.wait_for(task, timeout=10)

    assert [sid for method, sid in peer.posts if method == "tools/call"] == ["s1"]
    assert sum(method == "prompts/list" for method, _ in peer.posts) == 1
    assert not peer.effects and len(model.calls) == 1
    assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize("retry", [True, False])
@pytest.mark.parametrize("forget", [True, False])
@pytest.mark.parametrize("delegate", ["direct", "task", "wrapper"])
async def test_recheck_before_each_mcp_listing_request(
    tmp_path: Path, retry: bool, forget: bool, delegate: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Listing(Peer):
        async def handle(self, request: Any) -> Any:
            response = await super().handle(request)
            if request.method != "POST" or json.loads(request.content)["method"] != "tools/list":
                return response
            if sum(method == "tools/list" for method, _ in self.posts) > 1:
                return response
            body = response.json()
            if retry:
                del body["result"]
                body["error"] = {"code": -32603, "message": "try again"}
            else:
                body["result"] = {"tools": [], "nextCursor": "more"}
            return http.Response(200, json=body, request=request)

    app = Assistant(tmp_path / "state")
    await app.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    peer = Listing()
    async with peer.server(max_retry_attempts=1) as server:
        if delegate == "task":
            list_tools = server.list_tools

            async def forward(*args: Any, **kwargs: Any) -> Any:
                return await asyncio.create_task(list_tools(*args, **kwargs))

            monkeypatch.setattr(server, "list_tools", forward)
        peer.hold = "tools/list"
        model = ScriptedModel([[assistant_message("done")]])
        transport = ForwardingServer(server) if delegate == "wrapper" else server
        agent = Agent(name="Support", model=model, mcp_servers=[transport])
        task = asyncio.create_task(
            app.run(agent, "Check my pet", scope=OWNER, channel="chat", request_id="one")
        )
        try:
            await asyncio.wait_for(peer.started.wait(), timeout=5)
            if forget:
                await app.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
        finally:
            peer.release.set()
        if forget:
            with pytest.raises(Conflict):
                await asyncio.wait_for(task, timeout=10)
            assert not model.calls
        else:
            assert (await asyncio.wait_for(task, timeout=10)).output == "done"
        assert sum(method == "tools/list" for method, _ in peer.posts) == (1 if forget else 2)


async def test_fresh_tasks_keep_the_same_mcp_approval_context(tmp_path: Path) -> None:
    allowances: list[int] = []

    async def check(ctx: Any, *args: Any) -> bool:
        allowances.append(ctx.context)
        if not ctx.context:
            return True
        ctx.context -= 1
        return False

    server = FakeMCPServer(require_approval=check)
    server.add_tool("lookup", {"type": "object", "properties": {}})
    model = ScriptedModel(
        [
            [function_call("lookup", {}, call_id="first")],
            [function_call("lookup", {}, call_id="second")],
        ]
    )
    agent = Agent[int](
        name="Support",
        model=model,
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": lambda *args: False},
    )
    with fresh_tasks(), pytest.raises(TurnRejected):
        await Assistant(tmp_path / "state").run(
            agent, "Look up twice", scope=OWNER, channel="chat", request_id="one", context=1
        )
    assert allowances == [1, 0]
    assert len(server.tool_calls) == 1


@pytest.mark.skipif(sys.version_info < (3, 11), reason="Explicit task contexts need Python 3.11")
async def test_sibling_completion_keeps_foreground_access(tmp_path: Path) -> None:
    finished = asyncio.Event()

    async def policy(*args: Any) -> bool:
        task = asyncio.current_task()
        assert task is not None
        task.add_done_callback(lambda _: finished.set())
        return False

    @function_tool(needs_approval=policy)
    async def lookup() -> str:
        return "available"

    class Hooks(RunHooks[Any]):
        async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
            if tool.name == "remember":
                await asyncio.wait_for(finished.wait(), timeout=5)

    async def approve(scope: Scope, changes: Changes) -> bool:
        return scope == OWNER and [(m.key, m.value) for m in changes.memories] == [
            ("seat", "window")
        ]

    calls = [
        function_call("lookup", {}, call_id="first"),
        function_call("remember", {"key": "seat", "value": "window"}, call_id="second"),
    ]
    app = Assistant(tmp_path / "state")
    agent = Agent(
        name="Travel", tools=[lookup], model=ScriptedModel([calls, [assistant_message("done")]])
    )
    with fresh_tasks("siblings"):
        receipt = await app.run(
            agent,
            "Save my seat",
            scope=OWNER,
            channel="chat",
            request_id="one",
            hooks=Hooks(),
            approve=approve,
        )
    assert receipt.memory_keys == ("seat",)
    assert (await app.profile(OWNER)).notes["seat"].value == "window"
    assert len(await app.history(OWNER, "chat")) == 2


@pytest.mark.skipif(sys.version_info < (3, 11), reason="Explicit task contexts need Python 3.11")
@pytest.mark.parametrize("delegate", [False, True])
async def test_overlapping_mcp_calls_recheck_permission_before_retry(
    tmp_path: Path, delegate: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = Assistant(tmp_path / "state")
    await app.set_memory(OWNER, "seat", "window", source_id="save", expected_revision=0)
    first, second = asyncio.Event(), asyncio.Event()
    calls: list[str] = []

    class Hooks(RunHooks[Any]):
        async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
            if tool.name == "second":
                await first.wait()

    async def send(name: str, arguments: Any) -> CallToolResult:
        calls.append(name)
        if name == "second":
            second.set()
            await asyncio.Event().wait()
        if calls == ["first"]:
            first.set()
            await second.wait()
            await app.set_memory(SETTINGS, "seat", None, source_id="remove", expected_revision=1)
            raise RuntimeError("retry")
        return CallToolResult(content=[])

    names = ("first", "second")
    server = make_server("stdio", max_retry_attempts=1, retry_backoff_seconds_base=0)
    if delegate:
        call_tool = server.call_tool

        async def forward(*args: Any, **kwargs: Any) -> Any:
            return (await asyncio.gather(call_tool(*args, **kwargs)))[0]

        monkeypatch.setattr(server, "call_tool", forward)
    catalog = ListToolsResult(tools=[Tool(name=name, inputSchema={}) for name in names])
    server.session = MagicMock(list_tools=AsyncMock(return_value=catalog), call_tool=send)
    model = ScriptedModel([[function_call(name, {}, call_id=name) for name in names]])
    with fresh_tasks("all"), pytest.raises(Conflict):
        await asyncio.wait_for(
            app.run(
                Agent(name="Travel", model=model, mcp_servers=[server]),
                "go",
                scope=OWNER,
                channel="chat",
                request_id="one",
                hooks=Hooks(),
            ),
            timeout=5,
        )
    assert calls == list(names)
    assert not await app.history(OWNER, "chat")


async def test_forwarded_mcp_call_cannot_retry_after_the_caller_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    sends: list[str] = []
    tasks: list[asyncio.Task[Any]] = []

    async def send(name: str, arguments: Any) -> CallToolResult:
        sends.append(name)
        if len(sends) == 1:
            started.set()
            await release.wait()
            raise RuntimeError("retry")
        return CallToolResult(content=[])

    server = make_server("stdio", max_retry_attempts=1, retry_backoff_seconds_base=0)
    catalog = ListToolsResult(tools=[Tool(name="read", inputSchema={})])
    server.session = MagicMock(list_tools=AsyncMock(return_value=catalog), call_tool=send)
    call_tool = server.call_tool

    async def forward(*args: Any, **kwargs: Any) -> Any:
        request = asyncio.create_task(call_tool(*args, **kwargs))
        tasks.append(request)
        return await asyncio.shield(request)

    monkeypatch.setattr(server, "call_tool", forward)
    app = Assistant(tmp_path / "state")
    model = ScriptedModel([[function_call("read", {}, call_id="one")]])
    run = asyncio.create_task(
        app.run(
            Agent(name="Travel", model=model, mcp_servers=[server]),
            "go",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert sends == ["read"]
    assert not await app.history(OWNER, "chat")


async def test_hook_task_can_start_realtime_after_turn(tmp_path: Path) -> None:
    finished = asyncio.Event()
    sessions: list[asyncio.Task[None]] = []

    async def start_voice() -> None:
        await finished.wait()
        server = make_server("stdio")
        server.session = MagicMock(
            list_tools=AsyncMock(return_value=list_page("list_tools", 0, last=True))
        )
        voice = RealtimeAgent(name="Voice", mcp_servers=[server])
        model = ScriptedRealtimeModel()
        async with await RealtimeRunner(voice, model=model).run():
            tools = model.connect_calls[0]["initial_model_settings"]["tools"]
            assert [tool.name for tool in tools] == ["tool_0"]
        assert model.closed

    class Hooks(RunHooks[Any]):
        async def on_agent_end(self, *args: Any, **kwargs: Any) -> None:
            sessions.append(asyncio.create_task(start_voice()))

    await Assistant(tmp_path / "state").run(
        Agent(name="Chat", model=ScriptedModel([[assistant_message("done")]])),
        "Call me",
        scope=OWNER,
        channel="chat",
        request_id="one",
        hooks=Hooks(),
    )
    finished.set()
    (session,) = sessions
    await session


@pytest.mark.parametrize("stream", [False, True])
async def test_fresh_tasks_keep_the_parent_check_and_profile(tmp_path: Path, stream: bool) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "seat", "window", source_id="seat", expected_revision=0)
    child_ready = asyncio.Event()
    child_model = ScriptedModel([[assistant_message("done")]])

    @input_guardrail
    async def reject(ctx: Any, agent: Any, text: Any) -> GuardrailFunctionOutput:
        await asyncio.wait_for(child_ready.wait(), timeout=5)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    @input_guardrail(run_in_parallel=False)
    async def ready(ctx: Any, agent: Any, text: Any) -> GuardrailFunctionOutput:
        child_ready.set()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    child = Agent(name="Child", model=child_model, input_guardrails=[ready])
    tool = child.as_tool("lookup", "Look up", on_stream=(lambda _: None) if stream else None)
    tool.timeout_seconds = 10
    parent = ScriptedModel([[function_call("lookup", {"input": "go"}, call_id="first")]])
    agent = Agent(name="Parent", model=parent, tools=[tool], input_guardrails=[reject])
    with fresh_tasks(), pytest.raises(InputGuardrailTripwireTriggered):
        await assistant.run(agent, "Hi", scope=OWNER, channel="chat", request_id="one")
    assert "window" in repr(parent.calls[0].input)
    assert not child_model.calls
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("checked", [False, True])
async def test_inline_input_builder_waits_for_the_parent_guardrail(
    tmp_path: Path, checked: bool
) -> None:
    ready = asyncio.Event()
    formatter = ScriptedModel([[assistant_message("formatted")]])
    worker = ScriptedModel([[assistant_message("done")]])
    config = RunConfig(tracing_disabled=True)

    @input_guardrail
    async def reject(*args: Any) -> GuardrailFunctionOutput:
        await asyncio.wait_for(ready.wait(), timeout=5)
        # Give the formatter a chance to run while the parent check is pending.
        await asyncio.sleep(0.05)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    @input_guardrail(run_in_parallel=False)
    async def signal(*args: Any) -> GuardrailFunctionOutput:
        ready.set()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    async def build(options: Any) -> str:
        agent = Agent(name="Formatter", model=formatter, input_guardrails=[signal])
        result = await Runner.run(agent, options["params"]["input"], run_config=config)
        return result.final_output_as(str)

    tool = Agent(name="Worker", model=worker).as_tool("lookup", "Look up", input_builder=build)
    model = ScriptedModel([[function_call("lookup", {"input": "go"}, call_id="one")]])
    agent = Agent(name="Parent", model=model, tools=[tool], input_guardrails=[reject])
    with pytest.raises(InputGuardrailTripwireTriggered):
        if checked:
            await Assistant(tmp_path / "state").run(
                agent, "hi", scope=OWNER, channel="chat", request_id="one"
            )
        else:
            await Runner.run(agent, "hi", run_config=config)
    assert not formatter.calls
    assert not worker.calls


@pytest.mark.parametrize("checked", [False, True])
@pytest.mark.parametrize("stream", [False, True])
async def test_timed_input_builder_cannot_start_a_checked_child_after_cancellation(
    tmp_path: Path, checked: bool, stream: bool
) -> None:
    events: list[str] = []

    async def build(options: Any) -> str:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            events.append("fallback")
            return "fallback"
        raise AssertionError("Expected cancellation")

    async def report(ctx: Any, error: Exception) -> str:
        assert isinstance(error, ToolTimeoutError)
        events.append("timeout")
        return "unavailable"

    worker = ScriptedModel([[assistant_message("child")]])
    tool = Agent(name="Worker", model=worker).as_tool(
        "lookup", "Look up", input_builder=build, on_stream=(lambda _: None) if stream else None
    )
    tool.timeout_seconds = 0.5
    tool.timeout_error_function = report
    parent = ScriptedModel(
        [[function_call("lookup", {"input": "go"}, call_id="first")], [assistant_message("done")]]
    )
    agent = Agent(name="Parent", model=parent, tools=[tool])
    if checked:
        with fresh_tasks():
            receipt = await Assistant(tmp_path / "state").run(
                agent, "Hi", scope=OWNER, channel="chat", request_id="one"
            )
        assert receipt.output == "done"
        assert not worker.calls
        assert events == ["fallback", "timeout"]
        assert any(item.get("output") == "unavailable" for item in parent.calls[1].input)
    else:
        result = await Runner.run(agent, "Hi", run_config=RunConfig(tracing_disabled=True))
        assert result.final_output == "done"
        assert len(worker.calls) == 1
        assert events == ["fallback"]


@pytest.mark.parametrize("kind", ["child", "function", "run"])
async def test_failed_tool_must_not_forward_forgotten_arguments(tmp_path: Path, kind: str) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    formatted: list[str] = []

    async def fail(call: ModelCall | str) -> ModelStep:
        await assistant.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
        raise ConnectionError("offline")

    def report(context: Any, error: Exception | None) -> str:
        formatted.append(context.tool_arguments)
        return "failed"

    async def lookup(input: str) -> str:
        await fail(input)
        return "ok"

    config = RunConfig()
    if kind == "child":
        child = Agent(name="Child", model=ScriptedModel([ModelStep.respond(fail)]))
        tool = child.as_tool("lookup", "Look up", failure_error_function=report)
    elif kind == "function":
        tool = function_tool(lookup, failure_error_function=report)
    else:
        tool = function_tool(lookup)
        config.tool_error_formatter = lambda args: report(args.run_context, args.error)
    model = ScriptedModel(
        [
            [function_call("lookup", {"input": "Pip"}, call_id="lookup")],
            [assistant_message("done")],
        ]
    )
    with pytest.raises(Conflict):
        await assistant.run(
            Agent(name="Parent", model=model, tools=[tool]),
            "hi",
            scope=OWNER,
            channel="chat",
            request_id="one",
            run_config=config,
        )
    assert not formatted
    assert len(model.calls) == 1


@pytest.mark.parametrize("kind", ["timeout", "tool_not_found", "approval_rejected"])
@pytest.mark.parametrize("forget", [False, True])
async def test_error_formatter_rechecks_after_waits(
    tmp_path: Path, kind: str, forget: bool
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    seen: list[str] = []

    async def edit() -> None:
        if forget:
            await assistant.set_memory(
                SETTINGS, "pet", None, source_id="forget", expected_revision=1
            )

    def report(source: str) -> str:
        seen.append(source)
        return "unavailable"

    @function_tool(timeout=0.5, timeout_error_function=lambda ctx, error: report("timeout"))
    async def lookup(pet: str) -> str:
        try:
            await asyncio.Event().wait()
        finally:
            await edit()
        return pet

    class Hooks(RunHooks[Any]):
        async def on_llm_end(self, *args: Any, **kwargs: Any) -> None:
            if kind == "tool_not_found":
                await edit()

    async def deny(*args: Any) -> CustomToolOnApprovalFunctionResult:
        await edit()
        return {"approve": False}

    custom = CustomTool(
        name="ask",
        description="ask",
        on_invoke_tool=lambda ctx, text: "ok",
        needs_approval=True,
        on_approval=deny,
    )
    call = (
        ResponseCustomToolCall(type="custom_tool_call", name="ask", call_id="one", input="Pip")
        if kind == "approval_rejected"
        else function_call(
            "lookup" if kind == "timeout" else "missing", {"pet": "Pip"}, call_id="one"
        )
    )
    model = ScriptedModel([[call], [assistant_message("Done")]])
    run = assistant.run(
        Agent(name="Parent", model=model, tools=[lookup, custom]),
        "Hi",
        scope=OWNER,
        channel="chat",
        request_id="one",
        hooks=Hooks(),
        run_config=RunConfig(
            tool_not_found_behavior="return_error_to_model",
            tool_error_formatter=lambda args: report(args.kind),
        ),
    )
    if forget:
        with pytest.raises(Conflict):
            await run
        assert not seen and len(model.calls) == 1
        assert not await assistant.history(OWNER, "chat")
    else:
        assert (await run).output == "Done"
        assert seen == [kind]


@pytest.mark.parametrize("boundary", ["filter", "start", "response"])
async def test_failed_child_validation_aborts_the_parent(
    tmp_path: Path, boundary: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    callbacks: list[str] = []
    fail_next = False
    original = Store.require_turn

    def require_turn(store: Store, turn: Any) -> None:
        nonlocal fail_next
        if fail_next:
            fail_next = False
            raise sqlite3.OperationalError("private details")
        original(store, turn)

    monkeypatch.setattr(Store, "require_turn", require_turn)

    class Hooks(RunHooks[Any]):
        async def on_agent_start(self, *args: Any, **kwargs: Any) -> None:
            if boundary == "filter":
                await assistant.set_memory(
                    SETTINGS, "pet", None, source_id="forget", expected_revision=1
                )

        async def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
            nonlocal fail_next
            fail_next = boundary == "start"

    def respond(call: ModelCall) -> ModelStep:
        nonlocal fail_next
        fail_next = boundary == "response"
        return ModelStep(output=[assistant_message("ok")])

    def app_filter(call: CallModelData[Any]) -> ModelInputData:
        if call.agent.name == "Child":
            callbacks.append("filter")
        return call.model_data

    def report(context: Any, error: Exception) -> str:
        callbacks.append("formatter")
        return "unavailable"

    child = Agent(name="Child", model=ScriptedModel([ModelStep.respond(respond)]))
    tool = child.as_tool("lookup", "Look up", hooks=Hooks(), failure_error_function=report)
    parent = ScriptedModel(
        [
            [function_call("lookup", {"input": "Pip"}, call_id="one")],
            [assistant_message("Done")],
        ]
    )
    with pytest.raises(Conflict if boundary == "filter" else TurnRejected) as caught:
        await assistant.run(
            Agent(name="Parent", model=parent, tools=[tool]),
            "Hi",
            scope=OWNER,
            channel="chat",
            request_id="one",
            run_config=RunConfig(call_model_input_filter=app_filter),
        )
    assert caught.value.__context__ is None and "private details" not in str(caught.value)
    assert callbacks == ([] if boundary == "filter" else ["filter"])
    assert len(parent.calls) == 1 and not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("expired", [True, False])
@pytest.mark.parametrize("stream", [True, False])
async def test_catching_a_failed_turn_check_cannot_resume_the_parent(
    tmp_path: Path, expired: bool, stream: bool
) -> None:
    armed = False
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    error = Conflict if expired else TurnRejected

    def clock() -> datetime:
        nonlocal armed
        if armed:
            armed = False
            if expired:
                return now + timedelta(hours=1)
            raise RuntimeError("Unavailable")
        return now

    child = Agent(name="Child", model=ScriptedModel([]))
    started, recovered = asyncio.Event(), asyncio.Event()
    late: list[str] = []

    async def on_stream(event: Any) -> None:
        if recovered.is_set():
            late.append(event["event"].type)
        started.set()
        await asyncio.wait_for(recovered.wait(), timeout=5)

    @function_tool(failure_error_function=None)
    async def lookup(ctx: ToolContext[Any]) -> str:
        nonlocal armed
        if stream:
            await asyncio.wait_for(started.wait(), timeout=5)
        armed = True
        with pytest.raises(error):
            await Runner.run(child, "Check", run_config=ctx.run_config)
        recovered.set()
        return "unavailable"

    app = Assistant(tmp_path / "state", clock=clock)
    call = function_call("lookup", {}, call_id="lookup")
    tool = lookup
    if stream:
        bridge = Agent(
            name="Bridge",
            model=ScriptedModel([[call]]),
            tools=[lookup],
            tool_use_behavior="stop_on_first_tool",
        )
        tool = bridge.as_tool("bridge", "Check", on_stream=on_stream)
        call = function_call("bridge", {"input": "Check"}, call_id="bridge")
    model = ScriptedModel([[call], [assistant_message("done")]])
    agent = Agent(name="Parent", model=model, tools=[tool])
    with pytest.raises(error):
        await app.run(agent, "Check", scope=OWNER, channel="chat", request_id="one")
    assert recovered.is_set() and not late and len(model.calls) == 1
    assert not await app.history(OWNER, "chat")
    receipt = await app.run(agent, "Check", scope=OWNER, channel="chat", request_id="one")
    assert receipt.output == "done"


async def test_tool_can_handle_an_inner_runner_rejection(tmp_path: Path) -> None:
    calls: list[str] = []

    @input_guardrail(run_in_parallel=False)
    async def reject(ctx: Any, agent: Any, input: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    @function_tool
    async def lookup() -> str:
        calls.append("lookup")
        return "ok"

    async def next_step(call: ModelCall) -> ModelStep:
        validator = Agent(name="Validator", input_guardrails=[reject], model=ScriptedModel([]))
        with pytest.raises(InputGuardrailTripwireTriggered):
            await Runner.run(validator, "check")
        return ModelStep(output=[function_call("lookup", {}, call_id="second")])

    @function_tool(failure_error_function=None)
    async def search() -> str:
        model = ScriptedModel(
            [
                [function_call("lookup", {}, call_id="first")],
                ModelStep.respond(next_step),
                [assistant_message("result")],
            ]
        )
        result = await Runner.run(Agent(name="Search", tools=[lookup], model=model), "go")
        return result.final_output_as(str, raise_if_incorrect_type=True)

    model = ScriptedModel(
        [[function_call("search", {}, call_id="search")], [assistant_message("done")]]
    )
    result = await Assistant(tmp_path / "state").run(
        Agent(name="Parent", model=model, tools=[search]),
        "go",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    assert result.output == "done"
    assert calls == ["lookup", "lookup"]


async def test_ordinary_session_can_consult_another_assistant_case(tmp_path: Path) -> None:
    app = Assistant(tmp_path / "state")

    def agent(name: str) -> Agent[Any]:
        return Agent(name=name, model=ScriptedModel([[assistant_message(name)]]))

    async def consult(
        old: list[TResponseInputItem], new: list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        inner = await app.run(
            agent("Settings"), "Check", scope=SETTINGS, channel="chat", request_id="settings"
        )
        assert inner.output == "Settings"
        return [*old, *new]

    async def prepare(
        old: list[TResponseInputItem], new: list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        with closing(SQLiteSession("helper", db_path=":memory:")) as session:
            await Runner.run(
                agent("Helper"),
                "Prepare",
                session=session,
                run_config=RunConfig(session_input_callback=consult),
            )
        return [*old, *new]

    result = await app.run(
        agent("Support"),
        "Help",
        scope=OWNER,
        channel="chat",
        request_id="support",
        run_config=RunConfig(session_input_callback=prepare),
    )
    assert result.output == "Support"
    assert len(await app.history(OWNER, "chat")) == len(await app.history(SETTINGS, "chat")) == 2


async def test_parent_can_handle_a_childs_input_guardrail(tmp_path: Path) -> None:
    errors: list[Exception] = []

    @input_guardrail(run_in_parallel=False)
    async def reject(ctx: Any, agent: Any, input: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    def report(context: Any, error: Exception) -> str:
        errors.append(error)
        return "unavailable"

    child = Agent(name="Child", model=ScriptedModel([]), input_guardrails=[reject])
    model = ScriptedModel(
        [
            [function_call("lookup", {"input": "private"}, call_id="lookup")],
            [assistant_message("Try again later")],
        ]
    )
    tool = child.as_tool("lookup", "Look up", failure_error_function=report)
    result = await Assistant(tmp_path / "state").run(
        Agent(name="Parent", model=model, tools=[tool]),
        "hi",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    assert result.output == "Try again later"
    (error,) = errors
    assert isinstance(error, InputGuardrailTripwireTriggered)
    assert error.run_data is None and error.__traceback__ is None


def test_cancelling_a_turn_during_the_worker_check_prevents_dispatch(tmp_path: Path) -> None:
    ready, release = threading.Event(), threading.Event()
    sent: list[str] = []

    class Hooks(RunHooks[Any]):
        async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
            checked = context.run_config.call_model_input_filter
            validate = checked.before_worker

            def pause() -> None:
                validate()
                ready.set()
                release.wait(timeout=5)

            checked.before_worker = pause

    @function_tool
    def send() -> str:
        sent.append("sent")
        return "sent"

    async def cancel() -> None:
        app = Assistant(tmp_path / "state")
        model = ScriptedModel([[function_call("send", {}, call_id="send")]])
        agent = Agent(name="Travel", model=model, tools=[send])
        task = asyncio.create_task(
            app.run(agent, "Hello", scope=OWNER, channel="chat", request_id="one", hooks=Hooks())
        )
        try:
            assert await asyncio.to_thread(ready.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        assert not await app.history(OWNER, "chat")

    # Closing the loop joins the worker even though nobody awaits its result.
    asyncio.run(cancel())
    assert not sent


async def test_timeout_during_the_final_function_check_stops_the_turn(tmp_path: Path) -> None:
    events: list[str] = []
    release = threading.Event()

    class Query(BaseModel):
        name: str

        @field_validator("name")
        @classmethod
        def prepared(cls, name: str) -> str:
            events.append("prepared")
            return name

    def clock() -> datetime:
        # Only delay the snapshot read after argument validation.
        if events == ["prepared"]:
            events.append("checking")
            release.wait(timeout=5)
        return datetime.now(timezone.utc)

    def report(*args: Any) -> str:
        events.append("formatter")
        return "timed out"

    async def lookup(query: Query) -> str:
        events.append("handler")
        return query.name

    lookup.__annotations__["query"] = Query
    tool = function_tool(lookup, timeout=0.5, timeout_error_function=report)
    call = function_call("lookup", {"query": {"name": "Pip"}}, call_id="one")
    model = ScriptedModel([[call], [assistant_message("done")]])
    app = Assistant(tmp_path / "state", clock=clock)
    agent = Agent(name="Travel", model=model, tools=[tool])
    try:
        with pytest.raises(ToolTimeoutError):
            await app.run(agent, "Look up", scope=OWNER, channel="chat", request_id="one")
    finally:
        release.set()
    assert events == ["prepared", "checking"]
    assert len(model.calls) == 1 and not await app.history(OWNER, "chat")


async def test_timing_out_before_dispatch_cannot_retry_an_unsent_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    started = threading.Event()
    before_send = _ProviderCheck.before_send

    def slow_read() -> None:
        started.set()
        release.wait(timeout=5)
        raise sqlite3.OperationalError("busy")

    async def check(self: _ProviderCheck) -> None:
        self._checks = SnapshotCheck(slow_read)
        await before_send(self)

    def retry(ctx: RetryPolicyContext) -> RetryDecision:
        pytest.fail("A local read never reached the provider")

    monkeypatch.setattr(_ProviderCheck, "before_send", check)
    model = ScriptedModel([[assistant_message("Should not run")]])
    agent = Agent(
        name="Travel",
        model=model,
        model_settings={"timeout": 0.2, "retry": {"max_retries": 1, "policy": retry}},
    )
    app = Assistant(tmp_path / "state")
    try:
        with pytest.raises(ModelTimeoutError):
            await app.run(agent, "Hello", scope=OWNER, channel="chat", request_id="one")
    finally:
        release.set()
    assert started.is_set()
    assert not model.calls and not await app.history(OWNER, "chat")


@pytest.mark.parametrize(
    "boundary",
    [
        "listing",
        "model",
        "retry",
        "predicate",
        "failure",
        "tool",
        "queued",
        "native",
        "native_result",
        "batch",
        "cleanup",
        "metadata",
    ],
)
@pytest.mark.parametrize("verdict_kind", ["reject", "raise", "cancel"])
async def test_parallel_guardrail_failure_stops_dispatch_during_sibling_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str, verdict_kind: str
) -> None:
    ready, cleanup, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    pending, cancelled = asyncio.Event(), asyncio.Event()
    draining = threading.Event()
    effects: list[str] = []
    failure = RuntimeError("Authorization unavailable")
    cause = LookupError("Policy unavailable")

    @input_guardrail
    async def verdict(ctx: Any, agent: Any, text: Any) -> GuardrailFunctionOutput:
        await ready.wait()
        if verdict_kind == "raise":
            raise failure from cause
        if verdict_kind == "cancel":
            raise asyncio.CancelledError
        return GuardrailFunctionOutput(output_info="denied", tripwire_triggered=True)

    @input_guardrail
    async def sibling(ctx: Any, agent: Any, text: Any) -> GuardrailFunctionOutput:
        try:
            await asyncio.Event().wait()
        finally:
            draining.set()
            cleanup.set()
            await release.wait()
        raise AssertionError("Expected cancellation")

    def observe(call: CallModelData[Any]) -> ModelInputData:
        # Keep cleanup pending until the speculative task stops.
        task = asyncio.current_task()
        assert task is not None
        task.add_done_callback(lambda _: release.set())
        return call.model_data

    class Hooks(RunHooks[Any]):
        async def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
            if boundary == "model":
                ready.set()
                await cleanup.wait()

        async def on_tool_start(self, *args: Any, **kwargs: Any) -> None:
            if boundary not in ("queued", "batch", "native_result", "cleanup", "metadata"):
                ready.set()
                await cleanup.wait()
            if boundary == "native" and verdict_kind == "reject":
                release.set()

        async def on_tool_end(self, *args: Any, **kwargs: Any) -> None:
            if boundary == "native_result":
                effects.append("end")

    if boundary == "queued":
        start = tool_execution.run_tool_start_hooks

        async def pause_after_start(*args: Any, **kwargs: Any) -> Any:
            check = await start(*args, **kwargs)
            ready.set()
            await cleanup.wait()
            return check

        monkeypatch.setattr(tool_execution, "run_tool_start_hooks", pause_after_start)

    async def retry(ctx: RetryPolicyContext) -> RetryDecision:
        effects.append("retry")
        ready.set()
        await cleanup.wait()
        return RetryDecision(True, delay=0)

    @function_tool
    def notify() -> str:
        effects.append("notify")
        return "ok"

    @function_tool
    async def parallel(slow: bool) -> str:
        if slow:
            pending.set()
            if boundary == "cleanup":
                ready.set()
            try:
                await release.wait()
                effects.append("late action")
            except asyncio.CancelledError:
                cancelled.set()
                if boundary == "cleanup":
                    raise ValueError("Cleanup failed") from None
                raise
        else:
            await pending.wait()
            ready.set()
            await cleanup.wait()
        return "ok"

    async def fail_after_verdict(call: ModelCall) -> ModelStep:
        ready.set()
        await cleanup.wait()
        raise ConnectionError("too late to retry")

    native, call = _native_tool("custom", None, effects)
    model = ScriptedModel([])
    servers = []
    mcp: FakeMCPServer | None = None
    if boundary == "listing":

        async def first_page(**kwargs: Any) -> Any:
            if kwargs:
                effects.append("next page")
            task = asyncio.current_task()
            assert task is not None
            task.add_done_callback(lambda _: release.set())
            ready.set()
            await cleanup.wait()
            return list_page("list_tools", 1, empty=True)

        server = make_server("stdio")
        server.session = MagicMock(list_tools=AsyncMock(side_effect=first_page))
        servers.append(server)
    elif boundary == "retry":
        model.enqueue(ConnectionError("retry me"))
    elif boundary == "failure":
        model.enqueue(ModelStep.respond(fail_after_verdict))
    elif boundary in ("tool", "queued", "predicate"):
        model.enqueue([function_call("notify", {}, call_id="send")])
        if boundary == "predicate":

            def first(context: Any, agent: AgentBase[Any]) -> bool:
                if model.calls:
                    ready.set()
                return True

            def second(context: Any, agent: AgentBase[Any]) -> bool:
                if model.calls:
                    effects.append("predicate")
                return True

            notify.is_enabled = first
            parallel.is_enabled = second
    elif boundary == "cleanup":
        model.enqueue([function_call("parallel", {"slow": True}, call_id="cancel")])
    elif boundary == "metadata":

        async def metadata(ctx: MCPToolMetaContext) -> None:
            ready.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()

        mcp = FakeMCPServer(tool_meta_resolver=metadata)
        mcp.add_tool("lookup", {"type": "object", "properties": {}})
        servers.append(mcp)
        model.enqueue([function_call("lookup", {}, call_id="lookup")])
    elif boundary in ("native", "native_result"):
        if boundary == "native_result":

            async def return_after_verdict(*args: Any) -> str:
                ready.set()
                await cleanup.wait()
                return "completed"

            def extract(context: Any) -> None:
                effects.append("extract")

            native.on_invoke_tool = return_after_verdict
            native.custom_data_extractor = extract
        model.enqueue([call])
    elif boundary == "batch":
        model.enqueue(
            [
                function_call("parallel", {"slow": True}, call_id="slow"),
                function_call("parallel", {"slow": False}, call_id="fast"),
            ]
        )
    model.enqueue([assistant_message("Should not run")])
    agent = Agent(
        name="Support",
        model=model,
        tools=[notify, native, parallel],
        mcp_servers=servers,
        input_guardrails=[verdict, sibling],
        model_settings={"retry": {"max_retries": 1, "policy": retry}, "timeout": 5},
    )

    def clock() -> datetime:
        if boundary == "predicate" and ready.is_set():
            # Hold the next permission read until the sibling starts cleanup.
            assert draining.wait(5)
        return datetime.now(timezone.utc)

    app = Assistant(tmp_path / "state", clock=clock)
    try:
        expected = {
            "raise": RuntimeError,
            "reject": InputGuardrailTripwireTriggered,
            "cancel": asyncio.CancelledError,
        }[verdict_kind]
        with (
            fresh_tasks() if boundary == "native_result" else nullcontext(),
            pytest.raises(expected) as error,
        ):
            await asyncio.wait_for(
                app.run(
                    agent,
                    "Hello",
                    scope=OWNER,
                    channel="chat",
                    request_id="one",
                    hooks=Hooks(),
                    run_config=RunConfig(call_model_input_filter=observe),
                ),
                timeout=10,
            )
    finally:
        release.set()
    if verdict_kind == "raise":
        assert error.value is failure
        assert error.value.__cause__ is cause
        if boundary in ("listing", "cleanup", "metadata"):
            assert error.value.__context__ is None
    if boundary == "metadata":
        assert mcp is not None and not mcp.tool_calls
    if boundary in ("batch", "cleanup", "metadata"):
        assert cancelled.is_set()
    assert len(model.calls) == (0 if boundary in ("listing", "model") else 1)
    assert effects == (["retry"] if boundary == "retry" else [])
    assert not await app.history(OWNER, "chat")


def _child_delta(index: int, part: str) -> ResponseTextDeltaEvent:
    return ResponseTextDeltaEvent(
        type="response.output_text.delta",
        sequence_number=index,
        output_index=0,
        content_index=0,
        item_id="message",
        delta=part,
        logprobs=[],
    )


async def test_checked_child_limits_stream_read_ahead(tmp_path: Path) -> None:
    # A ready stream must not run to completion while the SDK checks the next callback.
    parts = [str(n) for n in range(24)]
    delivered: list[str] = []
    pending: list[int] = []

    async def events(_: ModelCall) -> AsyncGenerator[TResponseStreamEvent, None]:
        # A model wrapper can reuse the delta while earlier updates wait for display.
        delta = _child_delta(0, "")
        for index, part in enumerate(parts):
            pending.append(index + 1 - len(delivered))
            delta.sequence_number = index
            delta.delta = part
            yield delta
        yield ResponseCompletedEvent(
            type="response.completed",
            sequence_number=len(parts),
            response=get_response_obj([assistant_message("".join(parts), item_id="message")]),
        )

    def observe(payload: Any) -> None:
        event = payload["event"]
        if event.type == "raw_response_event" and isinstance(event.data, ResponseTextDeltaEvent):
            delivered.append(event.data.delta)

    child = Agent(name="Child", model=ScriptedModel([ModelStep.stream(events)])).as_tool(
        "lookup",
        "Look up",
        on_stream=observe,
        on_stream_max_pending_events=1,
        failure_error_function=None,
    )
    model = ScriptedModel(
        [[function_call("lookup", {"input": "go"}, call_id="child")], [assistant_message("done")]]
    )
    turn = Assistant(tmp_path / "state").run(
        Agent(name="Parent", model=model, tools=[child]),
        "Check status",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    assert (await asyncio.wait_for(turn, timeout=10)).output == "done"
    assert delivered == parts
    # Allow a callback in flight, a queued callback and a delta on either side of forwarding.
    assert max(pending) <= 4


async def test_checked_child_deadline_interrupts_blocked_stream_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()
    interrupted = asyncio.Event()
    pulls: list[int] = []
    verify = SnapshotCheck.verify

    async def slow_read(check: SnapshotCheck) -> None:
        await release.wait()
        await verify(check)

    async def events(_: ModelCall) -> AsyncGenerator[TResponseStreamEvent, None]:
        # Hold the callback's permission read until the model deadline stops the provider.
        monkeypatch.setattr(SnapshotCheck, "verify", slow_read)
        try:
            for index in range(8):
                pulls.append(index)
                yield _child_delta(index, "a")
        finally:
            try:
                await release.wait()
            except asyncio.CancelledError:
                interrupted.set()
                raise
            finally:
                release.set()

    child = Agent(
        name="Child",
        model=ScriptedModel([ModelStep.stream(events)]),
        model_settings={"timeout": 0.5},
    ).as_tool(
        "lookup",
        "Look up",
        on_stream=lambda _: None,
        on_stream_max_pending_events=1,
        failure_error_function=None,
    )
    model = ScriptedModel([[function_call("lookup", {"input": "go"}, call_id="child")]])
    app = Assistant(tmp_path / "state")
    turn = app.run(
        Agent(name="Parent", model=model, tools=[child]),
        "Check status",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    task = asyncio.create_task(turn)
    try:
        await asyncio.wait({task}, timeout=5)
    finally:
        release.set()
    with pytest.raises(ModelTimeoutError):
        await asyncio.wait_for(task, timeout=5)
    assert interrupted.is_set()
    assert 0 < len(pulls) <= 4
    assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize("forget", [False, True])
async def test_recheck_before_forwarding_a_queued_child_event(tmp_path: Path, forget: bool) -> None:
    app = Assistant(tmp_path / "state")
    await app.set_memory(OWNER, "pet", "Pip", source_id="initial", expected_revision=0)
    finished = asyncio.Event()
    events: list[str] = []

    class Hooks(RunHooks[Any]):
        async def on_agent_end(self, *args: Any) -> None:
            finished.set()

    async def observe(payload: Any) -> None:
        events.append(payload["event"].type)
        if forget and len(events) == 1:
            await asyncio.wait_for(finished.wait(), timeout=5)
            await app.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)

    child = Agent(name="Child", model=ScriptedModel([[assistant_message("Pip")]])).as_tool(
        "lookup",
        "Look up",
        hooks=Hooks(),
        on_stream=observe,
        on_stream_max_pending_events=None if forget else 1,
        failure_error_function=None,
    )
    parent = ScriptedModel(
        [[function_call("lookup", {"input": "Pip"}, call_id="child")], [assistant_message("Done")]]
    )
    run = app.run(
        Agent(name="Parent", tools=[child], model=parent),
        "Check my pet",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    with fresh_tasks():
        if forget:
            with pytest.raises(Conflict):
                await run
            assert events == ["agent_updated_stream_event"]
            assert not await app.history(OWNER, "chat")
        else:
            assert (await run).output == "Done"
            assert events[-1] == "run_item_stream_event"


async def test_cancelled_guardrail_stops_a_waiting_child_stream(tmp_path: Path) -> None:
    started, stopped = asyncio.Event(), asyncio.Event()

    async def wait_for_data(call: ModelCall) -> ModelStep:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        pytest.fail("The speculative stream must be cancelled")

    @input_guardrail(run_in_parallel=True)
    async def stop(ctx: Any, agent: Any, input: Any) -> GuardrailFunctionOutput:
        await started.wait()
        raise asyncio.CancelledError("guardrail")

    child = Agent(
        name="Child",
        model=ScriptedModel([ModelStep.respond(wait_for_data)]),
        input_guardrails=[stop],
    )
    tool = child.as_tool(
        "lookup", "Look up", on_stream=lambda event: None, failure_error_function=None
    )
    model = ScriptedModel([[function_call("lookup", {"input": "query"}, call_id="one")]])
    app = Assistant(tmp_path / "state")
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(
            app.run(
                Agent(name="Parent", model=model, tools=[tool]),
                "go",
                scope=OWNER,
                channel="chat",
                request_id="one",
            ),
            timeout=5,
        )
    assert stopped.is_set()
    assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize(("parallel", "after_tool"), [(True, False), (False, False), (False, True)])
async def test_cancelled_turn_cannot_dispatch_fallback_input(
    tmp_path: Path, parallel: bool, after_tool: bool
) -> None:
    ready, checked = asyncio.Event(), asyncio.Event()
    sent: list[str] = []

    @input_guardrail
    async def allow(ctx: Any, agent: Any, text: Any) -> GuardrailFunctionOutput:
        checked.set()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @function_tool
    async def send() -> None:
        sent.append("sent")

    async def filter_input(call: CallModelData[Any]) -> ModelInputData:
        if not ready.is_set() and (not after_tool or model.calls):
            if parallel:
                await checked.wait()
            ready.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # A fallback is valid input, but the caller has abandoned this turn.
                return call.model_data
        return call.model_data

    model = ScriptedModel(
        [
            *([[function_call("recall", {"key": "seat"}, call_id="read")]] if after_tool else []),
            [function_call("send", {}, call_id="send")],
            [assistant_message("done")],
        ]
    )
    app = Assistant(tmp_path / "state")
    agent = Agent(
        name="Mail", tools=[send], model=model, input_guardrails=[allow] if parallel else []
    )
    task = asyncio.create_task(
        app.run(
            agent,
            "Send",
            scope=OWNER,
            channel="chat",
            request_id="one",
            run_config=RunConfig(call_model_input_filter=filter_input),
        )
    )
    await asyncio.wait_for(ready.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert len(model.calls) == int(after_tool) and not sent
    assert not await app.history(OWNER, "chat")

    await app.run(agent, "Send", scope=OWNER, channel="chat", request_id="one")
    assert sent == ["sent"]


async def test_cancelled_child_filter_cannot_restart_dispatch(tmp_path: Path) -> None:
    waiting, resumed, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def on_stream(event: Any) -> None:
        await waiting.wait()
        raise asyncio.CancelledError

    async def filter_input(call: CallModelData[Any]) -> ModelInputData:
        if call.agent.name == "Child":
            task = asyncio.current_task()
            assert task is not None
            task.add_done_callback(lambda _: stopped.set())
            waiting.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Return fallback input while the parent still has permission to continue.
                await resumed.wait()
        elif waiting.is_set():
            resumed.set()
            await stopped.wait()
        return call.model_data

    child = ScriptedModel([[assistant_message("late")]])
    tool = Agent(name="Child", model=child).as_tool("ask", "Ask", on_stream=on_stream)
    parent = ScriptedModel(
        [[function_call("ask", {"input": "hi"}, call_id="one")], [assistant_message("done")]]
    )
    receipt = await asyncio.wait_for(
        Assistant(tmp_path / "state").run(
            Agent(name="Parent", model=parent, tools=[tool]),
            "hi",
            scope=OWNER,
            channel="chat",
            request_id="one",
            run_config=RunConfig(call_model_input_filter=filter_input),
        ),
        timeout=5,
    )
    assert receipt.output == "done" and stopped.is_set()
    assert not child.calls


async def test_stream_forwarding_observes_cleanup_failure(tmp_path: Path) -> None:
    class LateFailure(RuntimeError):
        pass

    active = asyncio.Event()
    stopped = asyncio.Event()
    unhandled: list[str] = []

    async def respond(call: ModelCall) -> ModelStep:
        active.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.set()
            raise LateFailure("Cleanup failed") from None
        pytest.fail("The child did not stop")

    async def forward(event: Any) -> None:
        await active.wait()
        raise asyncio.CancelledError

    child = Agent(name="Child", model=ScriptedModel([ModelStep.respond(respond)])).as_tool(
        "check", "Check", on_stream=forward
    )
    parent = ScriptedModel(
        [[function_call("check", {"input": "hi"}, call_id="check")], [assistant_message("done")]]
    )
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()

    def capture(loop: asyncio.AbstractEventLoop, details: dict[str, Any]) -> None:
        if isinstance(details.get("exception"), LateFailure):
            unhandled.append(details["message"])
        elif previous is not None:
            previous(loop, details)
        else:
            loop.default_exception_handler(details)

    loop.set_exception_handler(capture)
    try:
        receipt = await asyncio.wait_for(
            Assistant(tmp_path / "state").run(
                Agent(name="Support", model=parent, tools=[child]),
                "hi",
                scope=OWNER,
                channel="chat",
                request_id="one",
            ),
            timeout=5,
        )
        assert receipt.output == "done"
        await asyncio.wait_for(stopped.wait(), timeout=5)
        await asyncio.sleep(0)
        gc.collect()
        assert not unhandled
    finally:
        loop.set_exception_handler(previous)


@pytest.mark.parametrize("mode", ["direct", "stream", "overflow", "cancel_callback"])
async def test_nested_interruption_cannot_commit_or_retain_a_private_turn(
    tmp_path: Path, mode: str
) -> None:
    class Private:
        pass

    forwarding = asyncio.Event()
    decided = asyncio.Event()

    async def require_approval(*args: Any) -> bool:
        if mode in ("overflow", "cancel_callback"):
            await forwarding.wait()
            task = asyncio.current_task()
            assert task is not None
            task.add_done_callback(lambda _: decided.set())
        return True

    @function_tool(needs_approval=require_approval)
    async def pending() -> str:
        pytest.fail("The tool ran without approval")

    @function_tool
    async def read() -> str:
        return "ok"

    async def approve(*args: Any) -> bool:
        pytest.fail("A proposal survived a nested interruption")

    assistant = Assistant(tmp_path / "state")

    async def run() -> weakref.ReferenceType[Private]:
        context = Private()
        outputs: list[str] = []

        async def forward(payload: Any) -> None:
            # Start the callback before the decision. A pending approval
            # now stops dispatch of the queued tool outputs.
            event = payload["event"]
            if (
                getattr(event, "name", None) == "tool_called"
                and event.item.raw_item.call_id == "ask"
            ):
                outputs.append("received")
                forwarding.set()
                if mode == "overflow":
                    await asyncio.Event().wait()
                if mode == "cancel_callback":
                    await decided.wait()
                    raise asyncio.CancelledError
            if getattr(event, "name", None) == "tool_output":
                pytest.fail("A queued callback started after approval became pending")

        calls = [function_call("read", {}, call_id=f"read-{i}") for i in range(3)]
        calls.append(function_call("pending", {}, call_id="ask"))
        worker = ScriptedModel([calls])
        child = Agent(name="Worker", model=worker, tools=[read, pending]).as_tool(
            "check",
            "Check",
            on_stream=forward if mode != "direct" else None,
            on_stream_max_pending_events=1 if mode == "overflow" else None,
        )
        model = ScriptedModel(
            [
                [function_call("remember", {"key": "pet", "value": "Pip"}, call_id="save")],
                [function_call("check", {"input": "Pip"}, call_id="check")],
                [assistant_message("Done")],
            ]
        )
        with pytest.raises(TurnRejected, match="approval"):
            await assistant.run(
                Agent(name="Support", model=model, tools=[child]),
                "Remember Pip and check",
                scope=OWNER,
                channel="chat",
                request_id="one",
                context=context,
                approve=approve,
                run_config=RunConfig(
                    tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1)
                ),
            )
        assert len(model.calls) == 2
        if mode in ("overflow", "cancel_callback"):
            assert decided.is_set()
            assert outputs == ["received"]
        return weakref.ref(context)

    reference = await asyncio.wait_for(run(), timeout=10)
    await asyncio.sleep(0)
    gc.collect()
    assert reference() is None
    assert not (await assistant.profile(OWNER)).notes
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("stream", [False, True])
async def test_reusing_the_foreground_agent_as_a_tool_does_not_share_personal_access(
    tmp_path: Path, stream: bool
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "private-marker", source_id="set", expected_revision=0)
    child = ScriptedModel(
        [
            [function_call("consult", {"input": "public task"}, call_id="consult")],
            [assistant_message("Done")],
        ]
    )
    worker = Agent[Any](name="Worker", model=child)

    class Register(RunHooks[Any]):
        async def on_agent_start(self, context: Any, agent: Agent[Any]) -> None:
            worker.tools.append(
                agent.as_tool(
                    "consult", "Consult", on_stream=(lambda event: None) if stream else None
                )
            )

    async def approve(scope: Scope, changes: Changes) -> bool:
        pytest.fail("A nested run proposed an edit")

    model = ScriptedModel(
        [
            [function_call("delegate", {"input": "public task"}, call_id="delegate")],
            [
                function_call("recall", {"key": "pet"}, call_id="read"),
                function_call("remember", {"key": "tone", "value": "quiet"}, call_id="edit"),
            ],
            [assistant_message("Done")],
            [assistant_message("Done")],
        ]
    )
    result = await assistant.run(
        Agent(name="Support", model=model, tools=[worker.as_tool("delegate", "Delegate")]),
        "Help",
        scope=OWNER,
        channel="chat",
        request_id="one",
        hooks=Register(),
        approve=approve,
    )
    assert result.memory_keys == ()
    assert "private-marker" in str(model.calls[0].input)
    assert "private-marker" in str(model.calls[-1].input)
    assert "private-marker" not in str(model.calls[1:-1])
    assert "private-marker" not in str(child.calls)
    assert "tone" not in (await assistant.profile(OWNER)).notes


async def test_cached_agent_clone_cannot_recall_another_users_preferences(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(
        OWNER, "pet", "private-marker", source_id="initial", expected_revision=0
    )
    child = ScriptedModel(
        [[function_call("recall", {"key": "pet"}, call_id="read")], [assistant_message("Done")]]
    )

    class Cache(RunHooks[Any]):
        helper: Any = None

        async def on_agent_start(self, context: Any, agent: Agent[Any]) -> None:
            if self.helper is None:
                self.helper = agent.clone(name="Worker", model=child).as_tool("helper", "Help")
            agent.tools.append(self.helper)

    hooks = Cache()
    await assistant.run(
        Agent(name="First", model=ScriptedModel([[assistant_message("Hello")]])),
        "Hello",
        scope=OWNER,
        channel="chat",
        request_id="one",
        hooks=hooks,
    )
    second = ScriptedModel(
        [[function_call("helper", {"input": "Pet?"}, call_id="help")], [assistant_message("Done")]]
    )
    await assistant.run(
        Agent(name="Second", model=second),
        "Pet?",
        scope=OWNER.model_copy(update={"tenant": "other"}),
        channel="chat",
        request_id="two",
        hooks=hooks,
    )
    assert child.calls
    assert all("private-marker" not in str(c.input) for c in [*child.calls, *second.calls])


async def test_deletion_during_a_slow_tool_prevents_the_next_model_call(tmp_path: Path) -> None:
    path = tmp_path / "state"
    assistant, editor = Assistant(path), Assistant(path)
    await assistant.set_memory(OWNER, "pet", "OldName", source_id="initial", expected_revision=0)
    waiting = asyncio.Event()
    resume = asyncio.Event()

    @function_tool
    async def status() -> str:
        waiting.set()
        await resume.wait()
        return "checked"

    model = ScriptedModel(
        [
            [function_call("status", {}, call_id="lookup")],
            [assistant_message("This second call should never run")],
        ]
    )
    task = asyncio.create_task(
        assistant.run(
            Agent(name="Support", model=model, tools=[status]),
            "status?",
            scope=OWNER,
            channel="voice",
            request_id="lookup",
        )
    )
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        assert "OldName" in str(model.calls[0].input)
        await editor.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
    finally:
        resume.set()
    with pytest.raises(Conflict):
        await task
    assert len(model.calls) == 1
    assert not await editor.history(OWNER, "voice")


@pytest.mark.parametrize("boundary", ["read", "before_merge", "merge", "write", "between"])
async def test_forgotten_history_cannot_reach_the_next_input_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "OldName", source_id="initial", expected_revision=0)
    model = ScriptedModel([[assistant_message("OldName")]])
    agent = Agent[Any](name="Support", model=model)
    await assistant.run(agent, "My pet?", scope=OWNER, channel="chat", request_id="first")
    callbacks: list[str] = []

    async def forget() -> None:
        await assistant.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)

    if boundary in ("read", "before_merge"):
        read = SQLiteSession.get_items

        async def read_then_forget(
            session: SQLiteSession, limit: int | None = None
        ) -> list[TResponseInputItem]:
            history = await read(session, limit=limit)
            await forget()
            return history

        monkeypatch.setattr(SQLiteSession, "get_items", read_then_forget)
    elif boundary == "write":
        save = SQLiteSession.add_items

        async def save_then_forget(session: SQLiteSession, items: list[TResponseInputItem]) -> None:
            await save(session, items)
            if any(item.get("content") == "Next?" for item in items):
                await forget()

        monkeypatch.setattr(SQLiteSession, "add_items", save_then_forget)

    async def merge(
        old: list[TResponseInputItem], new: list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        callbacks.append("merge")
        if boundary == "merge":
            await forget()
        return [*old, *new]

    @input_guardrail(run_in_parallel=False)
    async def edit(ctx: Any, agent: Agent[Any], items: Any) -> GuardrailFunctionOutput:
        await forget()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @input_guardrail(run_in_parallel=boundary == "between")
    def inspect_history(ctx: Any, agent: Agent[Any], items: Any) -> GuardrailFunctionOutput:
        callbacks.append("guardrail")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    with pytest.raises(Conflict):
        await assistant.run(
            agent.clone(
                input_guardrails=[edit, inspect_history]
                if boundary == "between"
                else [inspect_history]
            ),
            "Next?",
            scope=OWNER,
            channel="chat",
            request_id="second",
            run_config=RunConfig(
                session_input_callback=merge if boundary in ("before_merge", "merge") else None
            ),
        )
    assert callbacks == (["merge"] if boundary == "merge" else [])
    assert len(model.calls) == 1 and len(await assistant.history(OWNER, "chat")) == 2


async def test_recheck_when_async_host_filter_yields_to_an_editor(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "OldName", source_id="initial", expected_revision=0)

    async def filter_input(call: CallModelData[Any]) -> ModelInputData:
        await assistant.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
        return call.model_data

    model = ScriptedModel([[assistant_message("Stale")]])
    with pytest.raises(Conflict):
        await assistant.run(
            Agent(name="Support", model=model),
            "hi",
            scope=OWNER,
            channel="chat",
            request_id="hello",
            run_config=RunConfig(call_model_input_filter=filter_input),
        )
    assert not model.calls


@pytest.mark.parametrize("boundary", ["hook", "retry"])
async def test_each_model_attempt_uses_current_personal_data(tmp_path: Path, boundary: str) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "OldName", source_id="initial", expected_revision=0)

    async def forget() -> None:
        await assistant.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)

    class Editor(RunHooks[Any]):
        async def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
            await forget()

    async def retry(ctx: RetryPolicyContext) -> RetryDecision:
        await forget()
        return RetryDecision(True, delay=0)

    model = ScriptedModel([ConnectionError("transient"), [assistant_message("stale")]])
    with pytest.raises(Conflict):
        await assistant.run(
            Agent(name="Support", model=model),
            "hello",
            scope=OWNER,
            channel="chat",
            request_id="message",
            hooks=Editor() if boundary == "hook" else None,
            run_config={"model_settings": {"retry": {"max_retries": 1, "policy": retry}}},
        )
    assert len(model.calls) == int(boundary == "retry")
    assert not (await assistant.profile(OWNER)).notes
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("stream", [False, True])
async def test_nested_model_retry_cannot_resend_a_deleted_preference(
    tmp_path: Path, stream: bool
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "OldName", source_id="initial", expected_revision=0)

    async def retry(ctx: RetryPolicyContext) -> RetryDecision:
        await assistant.set_memory(SETTINGS, "pet", None, source_id="forgot", expected_revision=1)
        return RetryDecision(True, delay=0)

    worker = ScriptedModel([ConnectionError("transient"), [assistant_message("stale")]])
    nested = Agent(
        name="Worker", model=worker, model_settings={"retry": {"policy": retry, "max_retries": 1}}
    )
    model = ScriptedModel([[function_call("check", {"input": "OldName"}, call_id="one")]])
    tool = nested.as_tool("check", "Check", on_stream=(lambda event: None) if stream else None)
    with pytest.raises(Conflict):
        await assistant.run(
            Agent(name="Support", model=model, tools=[tool]),
            "Check my pet",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert len(worker.calls) == 1
    assert worker.calls[0].streamed == stream
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("binding", ["session", "conversation_id", "previous_response_id"])
async def test_agent_tool_cannot_bind_external_history(
    tmp_path: Path, stream: bool, binding: str
) -> None:
    assistant = Assistant(tmp_path / "state")
    session = SQLiteSession("another-user")
    try:
        await session.add_items([{"role": "user", "content": "private history"}])
        original = await session.get_items()
        worker = ScriptedModel([[assistant_message("child")]])
        tool = Agent(name="Worker", model=worker).as_tool(
            "check",
            "Check",
            session=session if binding == "session" else None,
            conversation_id="other" if binding == "conversation_id" else None,
            previous_response_id="prior" if binding == "previous_response_id" else None,
            on_stream=(lambda event: None) if stream else None,
        )
        parent = ScriptedModel(
            [
                [function_call("check", {"input": "personal"}, call_id="one")],
                [assistant_message("done")],
            ]
        )
        with pytest.raises(ValueError, match="external history"):
            await assistant.run(
                Agent(name="Support", model=parent, tools=[tool]),
                "hello",
                scope=OWNER,
                channel="chat",
                request_id="one",
            )
        assert not parent.calls and not worker.calls
        assert await session.get_items() == original
        assert not await assistant.history(OWNER, "chat")
    finally:
        session.close()


@pytest.mark.parametrize("enabled", [False, True])
async def test_only_enabled_namespaced_agent_tools_must_be_local(
    tmp_path: Path, enabled: bool
) -> None:
    assistant = Assistant(tmp_path / "state")
    child = Agent(name="Worker").as_tool(
        "check", "Check", conversation_id="other", is_enabled=enabled
    )
    tools = tool_namespace(name="data", description="Data", tools=[child])
    model = ScriptedModel([[assistant_message("ok")]])
    run = assistant.run(
        Agent(name="Support", model=model, tools=[*tools]),
        "hello",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    if enabled:
        with pytest.raises(ValueError, match="external history"):
            await run
        assert not model.calls
    else:
        assert (await run).output == "ok"


async def test_agent_tool_must_inherit_snapshot_checks(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state")
    worker = ScriptedModel([[assistant_message("unexpected")]])
    tool = Agent(name="Worker", model=worker).as_tool(
        "check", "Check", run_config={"tracing_disabled": True}
    )
    parent = ScriptedModel([[assistant_message("unexpected")]])
    with pytest.raises(ValueError, match="inherit"):
        await assistant.run(
            Agent(name="Support", model=parent, tools=[tool]),
            "hello",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert not parent.calls and not worker.calls
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("cancel", [False, True])
async def test_lease_cleanup_failure_does_not_replace_the_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, cancel: bool
) -> None:
    def locked(store: Store, scope: Scope, token: str) -> None:
        raise sqlite3.OperationalError("private failure")

    monkeypatch.setattr(Store, "release", locked)
    assistant = Assistant(tmp_path / "state")

    async def fail(call: ModelCall) -> ModelStep:
        if cancel:
            raise asyncio.CancelledError
        raise RuntimeError("primary failure")

    model = ScriptedModel([ModelStep.respond(fail)])
    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        await assistant.run(
            Agent(name="Support", model=model),
            "hello",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert "lease" in caplog.text and "private failure" not in caplog.text


async def test_skip_private_model_call_after_an_edit_during_live_lookup(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    assistant = Assistant(tmp_path / "state", clock=lambda: now)
    await assistant.set_memory(OWNER, "pet", "OldName", source_id="initial", expected_revision=0)
    check = await assistant.schedule(
        OWNER, request_id="wake", when=now + timedelta(seconds=1), timezone="UTC", condition="Check"
    )
    now += timedelta(seconds=2)
    model = ScriptedModel([[assistant_message('{"action":"silent","message":null}')]])

    async def authorize(scope: Scope, job: Check, decision: Decision | None) -> bool:
        return True

    async def evaluate(view: CheckView) -> Decision:
        await assistant.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
        return await decide(view, facts={"online": True}, model=model)

    async def deliver(intent: Delivery) -> DeliveryResult:
        pytest.fail("A stale decision cannot be delivered")

    outcomes = await assistant.drain_due(authorize=authorize, evaluate=evaluate, deliver=deliver)
    assert outcomes == [Outcome(check.occurrence_id, "stale")]
    assert not model.calls


@pytest.mark.parametrize("boundary", ["begin", "accept", "conflict", "release"])
async def test_cancellation_settles_the_sqlite_mutation_and_replay_is_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    path = tmp_path / "state"
    assistant = Assistant(path)
    reached = threading.Event()
    proceed = threading.Event()
    method = "accept" if boundary == "conflict" else boundary
    original = getattr(Store, method)

    def pause(store: Store, *args: Any, **kwargs: Any) -> Any:
        if boundary == "begin":
            result = original(store, *args, **kwargs)
        reached.set()
        released = proceed.wait(timeout=8)
        assert released
        return result if boundary == "begin" else original(store, *args, **kwargs)

    @output_guardrail
    async def reject(ctx: Any, agent: Any, output: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info="denied", tripwire_triggered=True)

    with monkeypatch.context() as patch:
        patch.setattr(Store, method, pause)
        model = ScriptedModel([[assistant_message("Committed")]])
        task = asyncio.create_task(
            assistant.run(
                Agent(
                    name="Support",
                    model=model,
                    output_guardrails=[reject] if boundary == "release" else [],
                ),
                "hello",
                scope=OWNER,
                channel="voice",
                request_id="id",
                memory_keys=[],
            )
        )
        try:
            ready = await asyncio.to_thread(reached.wait, 5)
            assert ready
            if boundary == "conflict":
                await assistant.set_memory(
                    OWNER, "seat", "excluded", source_id="edit", expected_revision=0
                )
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        finally:
            proceed.set()
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        error: BaseException | None = caught.value
        while error is not None:
            assert isinstance(error, asyncio.CancelledError) and error.__cause__ is None
            error = error.__context__

    restarted = Assistant(path)
    retry_model = ScriptedModel([[assistant_message("Retried")]])
    receipt = await restarted.run(
        Agent(name="Support", model=retry_model),
        "hello",
        scope=OWNER,
        channel="voice",
        request_id="id",
        memory_keys=[],
    )
    assert receipt.sequence == 1
    assert receipt.output == ("Committed" if boundary == "accept" else "Retried")
    assert len(retry_model.calls) == int(boundary != "accept")
    assert len(await restarted.history(OWNER, "voice")) == 2
