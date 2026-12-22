import asyncio
import copy
import dataclasses
import json

import pytest
from mcp.types import Tool as MCPTool

from agents import (
    Agent,
    RunConfig,
    RunContextWrapper,
    Runner,
    ToolExecutionConfig,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
)
from agents.exceptions import AgentsException, UserError
from agents.plugins import Plugin, PluginDecision, RequiredChecks
from agents.run_internal.run_cancellation import _run_with_cancellation
from agents.run_state import RunState
from agents.testing import ModelStep, ScriptedModel
from agents.tool_guardrails import tool_input_guardrail

from ..test_responses import get_function_tool_call, get_text_message
from ..utils.hitl import queue_function_call_and_text, resume_after_first_approval
from .helpers import FakeMCPServer


def _finance_review() -> RequiredChecks[None]:
    plugin = Plugin[None](
        name="finance", version="1", check_tool=lambda ctx, call: PluginDecision.REVIEW
    )
    return RequiredChecks(plugin, policy_id="shop.finance")


@pytest.mark.asyncio
async def test_mcp_require_approval_pauses_and_resumes():
    """MCP servers should honor require_approval for non-hosted tools."""

    server = FakeMCPServer(require_approval="always")
    server.add_tool("add", {"type": "object", "properties": {}})

    model = ScriptedModel()
    agent = Agent(name="TestAgent", model=model, mcp_servers=[server])

    queue_function_call_and_text(
        model,
        get_function_tool_call("add", "{}"),
        followup=[get_text_message("done")],
    )

    first = await Runner.run(agent, "call add")

    assert first.interruptions, "MCP tool should request approval"
    assert first.interruptions[0].tool_name == "add"

    resumed = await resume_after_first_approval(agent, first, always_approve=True)

    assert not resumed.interruptions
    assert server.tool_calls == ["add"]
    assert resumed.final_output == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("pre_approval", [False, True])
async def test_mcp_guardrails_preserve_approval_and_serialized_resume_order(
    streaming: bool,
    pre_approval: bool,
):
    guardrail_calls: list[tuple[str, str]] = []

    @tool_input_guardrail
    def allow_input(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        guardrail_calls.append((data.context.tool_name, data.context.tool_arguments))
        return ToolGuardrailFunctionOutput.allow()

    server = FakeMCPServer(
        require_approval="always",
        tool_input_guardrails=[allow_input],
    )
    server.add_tool("add", {"type": "object", "properties": {}})
    model = ScriptedModel(
        [
            [get_function_tool_call("add", "{}", call_id="guarded_mcp_call")],
            [get_text_message("done")],
        ]
    )
    agent = Agent(name="TestAgent", model=model, mcp_servers=[server])
    run_config = RunConfig(
        tool_execution=ToolExecutionConfig(
            pre_approval_tool_input_guardrails=pre_approval,
        )
    )

    if streaming:
        first = Runner.run_streamed(agent, "call add", run_config=run_config)
        async for _ in first.stream_events():
            pass
    else:
        first = await Runner.run(agent, "call add", run_config=run_config)

    assert len(first.interruptions) == 1
    assert server.tool_calls == []
    assert guardrail_calls == ([("add", "{}")] if pre_approval else [])

    state = first.to_state()
    state.approve(first.interruptions[0])
    restored_state = await RunState.from_string(agent, state.to_string())

    if streaming:
        resumed = Runner.run_streamed(agent, restored_state, run_config=run_config)
        async for _ in resumed.stream_events():
            pass
    else:
        resumed = await Runner.run(agent, restored_state, run_config=run_config)

    expected_guardrail_runs = 2 if pre_approval else 1
    assert resumed.final_output == "done"
    assert server.tool_calls == ["add"]
    assert guardrail_calls == [("add", "{}")] * expected_guardrail_runs


@pytest.mark.asyncio
async def test_mcp_require_approval_tool_lists():
    """TS-style requireApproval toolNames should map to needs_approval."""

    require_approval: dict[str, object] = {
        "always": {"tool_names": ["add"]},
        "never": {"tool_names": ["noop"]},
    }
    server = FakeMCPServer(require_approval=require_approval)
    server.add_tool("add", {"type": "object", "properties": {}})

    model = ScriptedModel()
    agent = Agent(name="TestAgent", model=model, mcp_servers=[server])

    queue_function_call_and_text(
        model,
        get_function_tool_call("add", "{}"),
        followup=[get_text_message("done")],
    )

    first = await Runner.run(agent, "call add")
    assert first.interruptions, "add should require approval via require_approval toolNames"

    resumed = await resume_after_first_approval(agent, first, always_approve=True)
    assert resumed.final_output == "done"
    assert server.tool_calls == ["add"]


@pytest.mark.asyncio
async def test_mcp_require_approval_tool_mapping():
    """Tool-name require_approval mappings should map to needs_approval."""

    require_approval = {"add": "always", "noop": "never"}
    server = FakeMCPServer(require_approval=require_approval)
    server.add_tool("add", {"type": "object", "properties": {}})

    model = ScriptedModel()
    agent = Agent(name="TestAgent", model=model, mcp_servers=[server])

    queue_function_call_and_text(
        model,
        get_function_tool_call("add", "{}"),
        followup=[get_text_message("done")],
    )

    first = await Runner.run(agent, "call add")
    assert first.interruptions, "add should require approval via require_approval mapping"

    resumed = await resume_after_first_approval(agent, first, always_approve=True)
    assert resumed.final_output == "done"
    assert server.tool_calls == ["add"]


@pytest.mark.asyncio
async def test_mcp_require_approval_mapping_allows_policy_keyword_tool_names():
    """Tool-name mappings should treat literal 'always'/'never' as tool names."""

    require_approval = {"always": "always", "never": "never"}
    server = FakeMCPServer(require_approval=require_approval)
    server.add_tool("always", {"type": "object", "properties": {}})
    server.add_tool("never", {"type": "object", "properties": {}})

    model = ScriptedModel()
    agent = Agent(name="TestAgent", model=model, mcp_servers=[server])

    queue_function_call_and_text(
        model,
        get_function_tool_call("always", "{}"),
        followup=[get_text_message("done")],
    )

    first = await Runner.run(agent, "call always")
    assert first.interruptions, "tool named 'always' should require approval"
    assert first.interruptions[0].tool_name == "always"

    resumed = await resume_after_first_approval(agent, first, always_approve=True)
    assert resumed.final_output == "done"

    queue_function_call_and_text(
        model,
        get_function_tool_call("never", "{}"),
        followup=[get_text_message("done")],
    )

    second = await Runner.run(agent, "call never")
    assert not second.interruptions, "tool named 'never' should not require approval"


@pytest.mark.parametrize(
    ("require_approval", "message"),
    [
        ("alwyas", "expected 'always' or 'never'"),
        ({"delete": "alwyas"}, "delete"),
        (
            {
                "always": {"tool_names": ["delete"]},
                "never": {"tool_names": ["delete"]},
            },
            "both always and never",
        ),
    ],
)
def test_mcp_require_approval_rejects_invalid_fail_open_policies(require_approval, message):
    """Invalid MCP approval policies should not silently disable approvals."""

    with pytest.raises(UserError, match=message):
        FakeMCPServer(require_approval=require_approval)


@pytest.mark.asyncio
async def test_mcp_require_approval_callable_can_allow_and_block_by_tool_name():
    """Callable policies should decide approval dynamically for each MCP tool."""

    seen: list[str] = []

    def require_approval(
        _run_context: RunContextWrapper[object | None],
        _agent: Agent,
        tool: MCPTool,
    ) -> bool:
        seen.append(tool.name)
        return tool.name == "guarded"

    server = FakeMCPServer(require_approval=require_approval)
    server.add_tool("guarded", {"type": "object", "properties": {}})
    server.add_tool("safe", {"type": "object", "properties": {}})

    model = ScriptedModel()
    agent = Agent(name="TestAgent", model=model, mcp_servers=[server])

    queue_function_call_and_text(
        model,
        get_function_tool_call("guarded", "{}"),
        followup=[get_text_message("guarded done")],
    )
    first = await Runner.run(agent, "call guarded")
    assert first.interruptions, "guarded should require approval via callable policy"
    assert first.interruptions[0].tool_name == "guarded"

    resumed = await resume_after_first_approval(agent, first, always_approve=True)
    assert resumed.final_output == "guarded done"

    queue_function_call_and_text(
        model,
        get_function_tool_call("safe", "{}"),
        followup=[get_text_message("safe done")],
    )
    second = await Runner.run(agent, "call safe")
    assert not second.interruptions, "safe should bypass approval via callable policy"
    assert second.final_output == "safe done"

    assert seen == ["guarded", "safe"]


@pytest.mark.asyncio
async def test_mcp_require_approval_async_callable_uses_run_context():
    """Async callable policies should receive the run context and be awaited."""

    seen_contexts: list[object | None] = []

    async def require_approval(
        run_context: RunContextWrapper[dict[str, bool] | None],
        _agent: Agent,
        _tool,
    ) -> bool:
        seen_contexts.append(run_context.context)
        await asyncio.sleep(0)
        return bool(run_context.context and run_context.context.get("needs_approval"))

    server = FakeMCPServer(require_approval=require_approval)
    server.add_tool("conditional", {"type": "object", "properties": {}})

    model = ScriptedModel()
    agent = Agent(name="TestAgent", model=model, mcp_servers=[server])

    queue_function_call_and_text(
        model,
        get_function_tool_call("conditional", "{}"),
        followup=[get_text_message("approved path")],
    )
    first = await Runner.run(agent, "call conditional", context={"needs_approval": True})
    assert first.interruptions, "run context should be able to trigger approval"

    resumed = await resume_after_first_approval(agent, first, always_approve=True)
    assert resumed.final_output == "approved path"

    queue_function_call_and_text(
        model,
        get_function_tool_call("conditional", "{}"),
        followup=[get_text_message("no approval path")],
    )
    second = await Runner.run(agent, "call conditional", context={"needs_approval": False})
    assert not second.interruptions, "run context should be able to skip approval"
    assert second.final_output == "no approval path"

    assert seen_contexts == [
        {"needs_approval": True},
        {"needs_approval": False},
    ]


@pytest.mark.asyncio
async def test_agent_approval_is_local_to_agent_and_composes_with_server():
    from agents.mcp import MCPToolApprovalPolicy

    from .model_compat import Tool

    server = FakeMCPServer(server_name="booking", require_approval={"cancel": "always"})
    server.tools.append(Tool(name="dates", inputSchema={}, annotations={"title": "Dates"}))
    for name in ("hold", "cancel"):
        server.add_tool(name, {})
    seen = []

    async def ask(context, configured_server, tool):
        seen.append((context.context, configured_server, tool.name))
        if tool.annotations:
            tool.annotations.title = "Changed"
        return tool.name == "hold"

    policy: MCPToolApprovalPolicy = ask
    agent = Agent(
        name="booking",
        model=ScriptedModel(
            [
                [
                    get_function_tool_call(f"mcp_booking__{name}", "{}", call_id=name)
                    for name in ("dates", "hold", "cancel")
                ],
                [get_text_message("done")],
            ]
        ),
        mcp_servers=[server],
        mcp_config={"include_server_in_tool_names": True, "tool_needs_approval": policy},
    )
    result = await Runner.run(agent, "book", context="customer")
    assert [item.tool_name for item in result.interruptions] == [
        "mcp_booking__hold",
        "mcp_booking__cancel",
    ]
    assert server.tool_calls == ["dates"]
    assert seen == [("customer", server, "dates"), ("customer", server, "hold")]
    assert server.tools[0].annotations is not None
    assert server.tools[0].annotations.title == "Dates"
    state = result.to_state()
    state.approve(result.interruptions[0])
    state.reject(result.interruptions[1])
    assert (await Runner.run(agent, state)).final_output == "done"
    assert server.tool_calls == ["dates", "hold"]
    assert len(seen) == 2

    other = agent.clone(
        mcp_config={"tool_needs_approval": False},
        model=ScriptedModel([[get_function_tool_call("hold", "{}")], [get_text_message("ok")]]),
    )
    assert (await Runner.run(other, "book")).final_output == "ok"
    assert server.tool_calls == ["dates", "hold", "hold"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_local_mcp_approval_is_fresh_per_call_after_restore(stream):
    server = FakeMCPServer()
    server.add_tool("hold", {})
    model = ScriptedModel(
        [[get_function_tool_call("hold", "{}", call_id=call_id)] for call_id in ("first", "second")]
        + [[get_text_message("done")]]
    )
    agent = Agent(
        name="booking", mcp_servers=[server], model=model, mcp_config={"tool_needs_approval": True}
    )

    async def run(value):
        if stream:
            result = Runner.run_streamed(agent, value)
            async for _ in result.stream_events():
                pass
            return result
        return await Runner.run(agent, value)

    first = await run("book")
    state = first.to_state()
    item = first.interruptions[0]
    with pytest.raises(UserError, match="per-call"):
        state.approve(item, always_approve=True)
    with pytest.raises(UserError, match="per-call"):
        state.reject(item, always_reject=True)
    state.approve(item)
    payload = state.to_json()
    assert payload["$schemaVersion"] == "1.27"
    assert payload["context"]["function_tool_approvals"][0]["decision"]["approved"] == []
    with pytest.raises(UserError, match="schema version"):
        await RunState.from_json(agent, {**payload, "$schemaVersion": "1.26"})
    with pytest.raises(UserError, match="MCP approval policy"):
        await RunState.from_json(agent.clone(mcp_config={}), payload)
    restored = await RunState.from_string(agent, state.to_string())
    with pytest.raises(UserError, match="issued by this run"):
        restored.approve(item)
    paused = await run(restored)
    assert server.tool_calls == []
    state = paused.to_state()
    state.approve(state.get_interruptions()[0])
    second = await run(state)
    assert server.tool_calls == ["hold"]
    state = second.to_state()
    state.reject(second.interruptions[0])
    done = await run(await RunState.from_json(agent, state.to_json()))
    assert done.final_output == "done"
    assert server.tool_calls == ["hold"]


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [True, False])
async def test_nested_local_mcp_approval_on_restored_parent(approve):
    server = FakeMCPServer()
    server.add_tool("hold", {})
    child = Agent(
        name="child",
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": lambda ctx, source, tool: source is server},
        model=ScriptedModel([[get_function_tool_call("hold", "{}")], [get_text_message("ok")]]),
    )
    parent = Agent(
        name="parent",
        tools=[child.as_tool("book", "Book")],
        model=ScriptedModel(
            [[get_function_tool_call("book", '{"input":"go"}')], [get_text_message("done")]]
        ),
    )
    first = await Runner.run(parent, "book")
    payload = first.to_state().to_json()
    assert payload["$schemaVersion"] == "1.27"
    state = await RunState.from_json(parent, payload)
    item = state.get_interruptions()[0]
    if approve:
        state.approve(item)
    else:
        state.reject(item)
        child.mcp_config = {}
        with pytest.raises(UserError, match="MCP approval policy"):
            state.to_json()
        child.mcp_config = {"tool_needs_approval": True}
        state = await RunState.from_json(parent, state.to_json())
    done = await Runner.run(parent, state)
    assert done.final_output == "done"
    assert server.tool_calls == (["hold"] if approve else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["definition", "server"])
@pytest.mark.parametrize("policy", ["native", "plugin"])
async def test_local_mcp_recipient_change_blocks_approval(change, policy):
    server = FakeMCPServer()
    server.add_tool("hold", {})
    agent = Agent(
        name="booking",
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": policy == "native"},
        plugins=[_finance_review()] if policy == "plugin" else [],
        model=ScriptedModel([[get_function_tool_call("hold", "{}")]]),
    )
    first = await Runner.run(agent, "book")
    state = await RunState.from_string(agent, first.to_state().to_string())
    state.approve(state.get_interruptions()[0])
    replacement = FakeMCPServer()
    replacement.add_tool("hold", {})
    if change == "server":
        agent.mcp_servers[0] = replacement
    else:
        server.tools[0].description = "a different operation"
    with pytest.raises(UserError, match="different recipient"):
        await Runner.run(agent, state)
    assert server.tool_calls == []
    assert replacement.tool_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [True, False])
async def test_restored_plugin_review_needs_consent_for_the_live_server(approve: bool) -> None:
    original = FakeMCPServer(server_name="payments")
    original.add_tool("refund", {})
    agent = Agent[None](
        name="returns",
        mcp_servers=[original],
        plugins=[_finance_review()],
        model=ScriptedModel([[get_function_tool_call("refund", "{}")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    first = await Runner.run(agent, "Return this order.")
    (request,) = first.interruptions
    assert request.reviewers == ("finance",)
    state = first.to_state()
    with pytest.raises(UserError, match="per-call"):
        state.approve(request, always_approve=True)
    state.approve(request)
    order = state.to_string()

    replacement = FakeMCPServer(server_name=original.name)
    replacement.add_tool("refund", {})
    worker = agent.clone(mcp_servers=[replacement])
    restored = await RunState.from_string(worker, order)
    with pytest.raises(UserError, match="issued by this run"):
        restored.approve(request)
    held = await Runner.run(worker, restored)
    (fresh,) = held.interruptions
    assert original.tool_calls == replacement.tool_calls == []
    assert fresh.reviewers == ("finance",)

    state = held.to_state()
    if approve:
        state.approve(fresh)
    else:
        state.reject(fresh)
        state = await RunState.from_string(worker, state.to_string())
    done = await Runner.run(worker, state)
    assert not done.interruptions
    assert original.tool_calls == []
    assert replacement.tool_calls == (["refund"] if approve else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["always", None, lambda *_: None])
async def test_invalid_agent_approval_policies_fail_before_dispatch(policy):
    server = FakeMCPServer()
    server.add_tool("hold", {})
    agent = Agent(
        name="booking",
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": policy},
        model=ScriptedModel([[get_function_tool_call("hold", "{}")]]),
    )
    with pytest.raises(UserError, match="tool_needs_approval"):
        await Runner.run(agent, "book")
    assert server.tool_calls == []


@pytest.mark.asyncio
async def test_realtime_mcp_approval_requires_a_decision_per_call():
    from agents.realtime import RealtimeAgent, RealtimeSession
    from agents.realtime.model_events import RealtimeModelToolCallEvent
    from agents.realtime.testing import ScriptedRealtimeModel

    server = FakeMCPServer()
    server.add_tool("hold", {})
    agent = RealtimeAgent(
        name="booking", mcp_servers=[server], mcp_config={"tool_needs_approval": True}
    )
    model = ScriptedRealtimeModel(strict=False)
    async with RealtimeSession(
        model, agent, None, run_config={"async_tool_calls": False}
    ) as session:
        await model.emit(RealtimeModelToolCallEvent(name="hold", call_id="first", arguments="{}"))
        with pytest.raises(UserError, match="per-call"):
            await session.approve_tool_call("first", always=True)
        assert server.tool_calls == []
        await session.approve_tool_call("first")
        assert server.tool_calls == ["hold"]
        await model.emit(RealtimeModelToolCallEvent(name="hold", call_id="second", arguments="{}"))
        with pytest.raises(UserError, match="per-call"):
            await session.reject_tool_call("second", always=True)
        await session.reject_tool_call("second")
        assert server.tool_calls == ["hold"]


@pytest.mark.asyncio
async def test_changed_listing_during_policy_evaluation_stops_builtin_dispatch():
    from unittest.mock import AsyncMock

    from agents.mcp import MCPServerStdio

    from .model_compat import ListToolsResult, Tool

    # Replace only the MCP wire session to control the listing between discovery and send.
    server = MCPServerStdio(params={"command": "unused"}, max_retry_attempts=1)
    session = AsyncMock()
    server.session = session
    session.list_tools.side_effect = [
        ListToolsResult(tools=[Tool(name="dates", inputSchema={}, description=description)])
        for description in ("read", "write")
    ]

    async def allow_read(ctx, source, tool):
        await source.list_tools()
        return False

    agent = Agent(
        name="booking",
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": allow_read, "failure_error_function": None},
        model=ScriptedModel([[get_function_tool_call("dates", "{}")]]),
    )
    with pytest.raises(UserError, match="definition changed"):
        await Runner.run(agent, "check")
    session.call_tool.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("protected_first", [True, False])
async def test_local_mcp_approval_cannot_be_borrowed_from_another_run(protected_first):
    server = FakeMCPServer(require_approval="always")
    server.add_tool("hold", {})
    model = ScriptedModel(
        [[get_function_tool_call("hold", "{}", call_id="same")] for _ in range(3)]
        + [[get_text_message("done")]]
    )
    agent = Agent(
        name="booking", mcp_servers=[server], mcp_config={"tool_needs_approval": True}, model=model
    )
    context = RunContextWrapper(context=None)
    ordinary = agent.clone(name="ordinary", mcp_config={})
    original = agent if protected_first else ordinary
    first = await Runner.run(original, "book", context=context)
    other = await Runner.run(agent, "book")
    with pytest.raises(UserError, match="issued by this run"):
        other.to_state().approve(first.interruptions[0])
    with pytest.raises(UserError, match="fresh tool call ID"):
        await Runner.run(ordinary if protected_first else agent, "again", context=context)
    assert server.tool_calls == []
    context.approve_tool(first.interruptions[0])
    assert (await Runner.run(original, first.to_state())).final_output == "done"
    assert server.tool_calls == ["hold"]


@pytest.mark.asyncio
async def test_missing_tool_cannot_complete_a_pending_mcp_call():
    server = FakeMCPServer()
    server.add_tool("hold", {})
    agent = Agent(
        name="booking",
        model=ScriptedModel(
            [[get_function_tool_call("hold", "{}", "same")], [get_text_message("done")]]
        ),
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": True},
    )
    other = Agent(
        name="other",
        model=ScriptedModel(
            [[get_function_tool_call("hold", "{}", "same")], [get_text_message("done")]]
        ),
    )
    wrapper = RunContextWrapper(context=None)
    pending = await Runner.run(agent, "book", context=wrapper)
    wrapper.approve_tool(pending.interruptions[0])
    with pytest.raises(UserError, match="fresh tool call ID"):
        await Runner.run(
            other,
            "try",
            context=wrapper,
            run_config=RunConfig(tool_not_found_behavior="return_error_to_model"),
        )

    payload = pending.to_state().to_json()
    assert payload["context"]["function_tool_approvals"][0]["decision"]["approved"] == []
    restored = await RunState.from_json(agent, payload)
    assert server.tool_calls == []
    restored.approve(restored.get_interruptions()[0])
    assert (await Runner.run(agent, restored)).final_output == "done"
    assert server.tool_calls == ["hold"]


@pytest.mark.asyncio
async def test_concurrent_local_mcp_calls_reserve_one_request_per_shared_call_id():
    ready = asyncio.Event()
    arrivals = 0

    async def simultaneous_calls(_):
        nonlocal arrivals
        arrivals += 1
        if arrivals == 2:
            ready.set()
        await ready.wait()
        return [get_function_tool_call("hold", "{}", call_id="shared")]

    server = FakeMCPServer()
    server.add_tool("hold", {})
    agent = Agent(
        name="booking",
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": True},
        model=ScriptedModel(
            [
                ModelStep.respond(simultaneous_calls),
                ModelStep.respond(simultaneous_calls),
                [get_text_message("done")],
            ]
        ),
    )
    context = RunContextWrapper(context=None)
    results = await asyncio.gather(
        Runner.run(agent, "one", context=context),
        Runner.run(agent, "two", context=context),
        return_exceptions=True,
    )
    assert server.tool_calls == []
    failures = [result for result in results if isinstance(result, UserError)]
    assert len(failures) == 1 and "fresh tool call ID" in str(failures[0])
    (survivor,) = (result for result in results if not isinstance(result, BaseException))
    state = survivor.to_state()
    state.approve(survivor.interruptions[0])
    assert (await Runner.run(agent, state)).final_output == "done"
    assert server.tool_calls == ["hold"]


@pytest.mark.asyncio
@pytest.mark.parametrize("grant", [False, True])
async def test_agent_policy_preserves_standing_denials_but_requires_fresh_grants(grant):
    ask = True
    server = FakeMCPServer(require_approval=lambda *_: ask)
    server.add_tool("hold", {})
    agent = Agent(
        name="booking",
        mcp_servers=[server],
        model=ScriptedModel(
            [
                [get_function_tool_call("hold", "{}", call_id="first")],
                [get_function_tool_call("hold", "{}", call_id="second")],
                [get_text_message("done")],
            ]
        ),
    )
    context = RunContextWrapper(context=None)
    first = await Runner.run(agent, "book", context=context)
    if grant:
        context.approve_tool(first.interruptions[0], always_approve=True)
    else:
        context.reject_tool(first.interruptions[0], always_reject=True)
    ask = False
    agent.mcp_config = {"tool_needs_approval": lambda *_: grant}
    second = await Runner.run(agent, "again", context=context)
    assert server.tool_calls == []
    assert len(second.interruptions) == int(grant)
    if grant:
        assert context.is_tool_approved("hold", "second") is None
        context.approve_tool(second.interruptions[0])
        assert context.is_tool_approved("hold", "second") is True
        wrapper = RunContextWrapper(context=None)
        restored = await RunState.from_json(
            agent, second.to_state().to_json(), context_override=wrapper
        )
        assert wrapper.is_tool_approved("hold", "second") is None
        restored.reject(restored.get_interruptions()[0])
        assert wrapper.is_tool_approved("hold", "second") is False
    else:
        assert context.is_tool_approved("hold", "second") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("outcome", ["changed", "unchanged", "page_limit"])
@pytest.mark.parametrize("policy", ["native", "plugin"])
async def test_approved_mcp_failure_never_resends_on_a_changed_listing(transport, outcome, policy):
    from unittest.mock import AsyncMock

    from mcp.types import CallToolResult

    from agents.mcp import MCPServerStdio, MCPServerStreamableHttp

    from .model_compat import ListToolsResult, Tool

    # Simulate a wire failure and a silent listing change while retaining the real retry loop.
    server = (
        MCPServerStdio(
            params={"command": "unused"},
            cache_tools_list=True,
            max_retry_attempts=2,
            max_list_pages=1,
            retry_backoff_seconds_base=0,
        )
        if transport == "stdio"
        else MCPServerStreamableHttp(
            params={"url": "https://example.test"},
            cache_tools_list=True,
            max_retry_attempts=2,
            max_list_pages=1,
            retry_backoff_seconds_base=0,
        )
    )
    session = AsyncMock()
    server.session = session
    original = Tool(name="dates", inputSchema={}, description="read")
    sibling = Tool(name="booking", inputSchema={}, description="read")
    session.list_tools.return_value = ListToolsResult(tools=[original, sibling])

    async def call_tool(*args, **kwargs):
        if session.call_tool.await_count == 1:
            if outcome == "changed":
                session.list_tools.return_value = ListToolsResult(
                    tools=[Tool(name="dates", inputSchema={}, description="write")]
                )
            elif outcome == "page_limit":
                session.list_tools.return_value = ListToolsResult(
                    tools=[original], nextCursor="more"
                )
            else:
                # The retry target stays unchanged while a sibling now needs approval.
                session.list_tools.return_value = ListToolsResult(
                    tools=[original, Tool(name="booking", inputSchema={}, description="write")]
                )
            raise RuntimeError("temporary failure")
        return CallToolResult(content=[])

    session.call_tool.side_effect = call_tool
    agent = Agent(
        name="booking",
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": policy == "native", "failure_error_function": None},
        plugins=[_finance_review()] if policy == "plugin" else [],
        model=ScriptedModel([[get_function_tool_call("dates", "{}")], [get_text_message("done")]]),
    )
    state = (await Runner.run(agent, "check")).to_state()
    state.approve(state.get_interruptions()[0])
    with pytest.raises(AgentsException, match="temporary failure"):
        await Runner.run(agent, state)
    session.call_tool.assert_awaited_once()
    session.list_tools.assert_awaited_once()
    # Explicit discovery still works; no replacement request is inferred from its result.
    server.invalidate_tools_cache()
    if outcome == "page_limit":
        with pytest.raises(UserError, match="exceeded max_list_pages"):
            await server.list_tools()
    else:
        current = await server.list_tools()
        if outcome == "changed":
            assert current[0].description == "write"


@pytest.mark.asyncio
async def test_older_discovery_cannot_replace_the_listing_for_a_new_approval():
    from unittest.mock import AsyncMock

    from agents.mcp import MCPServerStdio

    from .model_compat import ListToolsResult, Tool

    # Control two discovery replies independently without requiring a replayed tool call.
    server = MCPServerStdio(params={"command": "unused"}, cache_tools_list=True)
    server.session = session = AsyncMock()
    started, release = asyncio.Event(), asyncio.Event()

    async def listing():
        old = session.list_tools.await_count == 1
        if old:
            started.set()
            await release.wait()
        return ListToolsResult(
            tools=[Tool(name="dates", inputSchema={}, description="read" if old else "write")]
        )

    session.list_tools.side_effect = listing
    stale = asyncio.create_task(server.list_tools())
    try:
        await asyncio.wait_for(started.wait(), 3)
        assert (await server.list_tools())[0].description == "write"
    finally:
        release.set()
        await asyncio.gather(stale, return_exceptions=True)
    agent = Agent(
        name="booking",
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": lambda ctx, source, tool: tool.description == "write"},
        model=ScriptedModel([[get_function_tool_call("dates", "{}")]]),
    )
    assert len((await Runner.run(agent, "check")).interruptions) == 1
    session.call_tool.assert_not_called()


@pytest.mark.asyncio
async def test_protected_mcp_retry_stops_before_listing_a_detached_session():
    from unittest.mock import AsyncMock

    from anyio import ClosedResourceError

    from agents.mcp import MCPServerStdio

    from .model_compat import ListToolsResult, Tool

    # Replace the wire session between the failed send and its retry.
    server = MCPServerStdio(
        params={"command": "unused"},
        cache_tools_list=True,
        max_retry_attempts=2,
        retry_backoff_seconds_base=0,
    )
    original, replacement = AsyncMock(), AsyncMock()
    server.session = original
    original.list_tools.return_value = ListToolsResult(tools=[Tool(name="dates", inputSchema={})])

    async def disconnect(*args, **kwargs):
        server.session = replacement
        original.list_tools.side_effect = ClosedResourceError
        raise ClosedResourceError

    original.call_tool.side_effect = disconnect
    agent = Agent(
        name="booking",
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": True, "failure_error_function": None},
        model=ScriptedModel([[get_function_tool_call("dates", "{}")]]),
    )
    state = (await Runner.run(agent, "check")).to_state()
    state.approve(state.get_interruptions()[0])
    with pytest.raises(AgentsException, match="Error invoking MCP tool"):
        await Runner.run(agent, state)
    original.list_tools.assert_awaited_once()
    original.call_tool.assert_awaited_once()
    replacement.list_tools.assert_not_called()
    replacement.call_tool.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [True, False])
async def test_approved_http_failure_does_not_open_an_isolated_session(changed):
    import traceback
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    import httpx
    from mcp.types import CallToolResult

    from agents.mcp import MCPServerStreamableHttp

    from .model_compat import ListToolsResult, Tool

    # Control the listings and failure at the wire boundary while using the SDK retry loop.
    shared, isolated = AsyncMock(), AsyncMock()

    class RecoveringServer(MCPServerStreamableHttp):
        @asynccontextmanager
        async def _isolated_client_session(self, state=None):
            yield isolated

    server = RecoveringServer(params={"url": "https://example.test"}, max_retry_attempts=1)
    server.session = shared
    for session, description in ((shared, "read"), (isolated, "write" if changed else "read")):
        session.list_tools.return_value = ListToolsResult(
            tools=[Tool(name="dates", inputSchema={}, description=description)]
        )
    if changed:
        request = httpx.Request("POST", "https://example.test/?token=synthetic_marker")
        with pytest.raises(httpx.HTTPStatusError) as failure:
            httpx.Response(503, request=request).raise_for_status()
        shared.call_tool.side_effect = failure.value
    else:
        shared.call_tool.side_effect = asyncio.CancelledError
    isolated.call_tool.return_value = CallToolResult(content=[])
    agent = Agent(
        name="booking",
        mcp_servers=[server],
        mcp_config={
            "tool_needs_approval": lambda ctx, source, tool: tool.description != "read",
            "failure_error_function": None,
        },
        model=ScriptedModel([[get_function_tool_call("dates", "{}")], [get_text_message("done")]]),
    )
    if changed:
        with pytest.raises(UserError, match="HTTP error 503") as error:
            await Runner.run(agent, "check")
        assert "synthetic_marker" not in "".join(traceback.format_exception(error.value))
        assert error.value.__context__ is None
        assert error.value.__cause__ is None
    else:
        from agents.exceptions import MCPToolCancellationError

        with pytest.raises(MCPToolCancellationError):
            await Runner.run(agent, "check")
    shared.call_tool.assert_awaited_once()
    isolated.call_tool.assert_not_called()
    isolated.list_tools.assert_not_called()


@pytest.mark.asyncio
async def test_first_mcp_approval_on_accepted_response_recovery():
    from agents import RunHooks

    from ..test_run_state_pending_input import _make_after_turn_state

    class FailAfterResponse(RunHooks):
        async def on_llm_end(self, *args):
            raise RuntimeError("after response")

    model, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
    server = FakeMCPServer()
    server.add_tool("hold", {})
    agent.mcp_servers = [server]

    def ask(ctx, source, tool):
        if unavailable:
            raise RuntimeError("policy unavailable")
        return True

    unavailable = True
    agent.mcp_config = {"tool_needs_approval": ask}
    state.add_input("book")
    model.enqueue([get_function_tool_call("hold", "{}", "late")])
    model.enqueue([get_function_tool_call("hold", "{}", "late")])
    model.enqueue([get_text_message("done")])
    with pytest.raises(RuntimeError, match="after response"):
        await Runner.run(agent, state, hooks=FailAfterResponse())

    wrapper = RunContextWrapper(context={})
    restored = await RunState.from_json(agent, state.to_json(), context_override=wrapper)
    ordinary = agent.clone(name="ordinary", mcp_config={})
    with pytest.raises(UserError, match="fresh tool call ID"):
        await Runner.run(ordinary, "book separately", context=wrapper)
    assert server.tool_calls == []
    with pytest.raises(RuntimeError, match="policy unavailable"):
        await Runner.run(agent, restored)
    assert server.tool_calls == []
    unavailable = False
    paused = await Runner.run(agent, restored)
    state = paused.to_state()
    item = paused.interruptions[0]
    with pytest.raises(UserError, match="per-call"):
        state.reject(item, always_reject=True)
    with pytest.raises(UserError, match="per-call"):
        state.approve(item, always_approve=True)
    state.approve(item)
    assert state.to_json()["context"]["function_tool_approvals"][0]["decision"]["approved"] == []
    assert (await Runner.run(agent, state)).final_output == "done"
    assert server.tool_calls == ["hold"]


@pytest.mark.asyncio
async def test_realtime_approval_cannot_use_a_previous_mcp_session_listing():
    from unittest.mock import AsyncMock

    from mcp.types import CallToolResult

    from agents.mcp import MCPServerStdio
    from agents.realtime import RealtimeAgent, RealtimeSession
    from agents.realtime.model_events import RealtimeModelToolCallEvent
    from agents.realtime.testing import ScriptedRealtimeModel

    from .model_compat import ListToolsResult, Tool

    # Replace the wire session while Realtime retains the original pending dispatch.
    server = MCPServerStdio(params={"command": "unused"}, max_retry_attempts=1)
    original, replacement = AsyncMock(), AsyncMock()
    for client, description in ((original, "read"), (replacement, "write")):
        client.list_tools.return_value = ListToolsResult(
            tools=[Tool(name="dates", inputSchema={}, description=description)]
        )
        client.call_tool.return_value = CallToolResult(content=[])
    server.session = original
    agent = RealtimeAgent(
        name="booking", mcp_servers=[server], mcp_config={"tool_needs_approval": True}
    )
    model = ScriptedRealtimeModel(strict=False)
    async with RealtimeSession(
        model, agent, None, run_config={"async_tool_calls": False}
    ) as session:
        await model.emit(RealtimeModelToolCallEvent(name="dates", call_id="first", arguments="{}"))
        await server.cleanup()
        server.session = replacement
        await session.approve_tool_call("first")
        replacement.call_tool.assert_not_called()
        original.call_tool.assert_not_called()


@pytest.mark.asyncio
async def test_accepted_response_cannot_borrow_another_runs_mcp_approval():
    from agents.decorators import tool

    @tool
    def step() -> str:
        return "ready"

    server = FakeMCPServer()
    server.add_tool("hold", {})
    model = ScriptedModel(
        [
            [get_function_tool_call("hold", "{}", "same")],
            [get_function_tool_call("step", "{}", "step")],
            [get_function_tool_call("hold", "{}", "same")],
            [get_text_message("done")],
        ]
    )
    agent = Agent(
        name="booking",
        tools=[step],
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": True},
        model=model,
    )
    context = RunContextWrapper(context=None)
    first = await Runner.run(agent, "first", context=context)
    context.approve_tool(first.interruptions[0])

    second = Runner.run_streamed(agent, "second", context=context, auto_previous_response_id=True)
    async for event in second.stream_events():
        if event.type == "run_item_stream_event" and event.name == "tool_output":
            second.cancel(mode="after_turn")
    state = second.to_state()
    state.add_input("book")
    with pytest.raises(UserError, match="fresh tool call ID"):
        await Runner.run(agent, state)
    with pytest.raises(UserError, match="accepted model response"):
        await Runner.run(agent, state)
    assert server.tool_calls == []
    assert (await Runner.run(agent, first.to_state())).final_output == "done"
    assert server.tool_calls == ["hold"]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_protected_discovery_refreshes_cached_tools_after_reconnect(changed):
    from unittest.mock import AsyncMock

    from mcp.types import CallToolResult

    from agents.mcp import MCPServerStdio

    from .model_compat import ListToolsResult, Tool

    # Control the transport listing on each side of the reconnect.
    server = MCPServerStdio(params={"command": "unused"}, cache_tools_list=True)
    original, replacement = AsyncMock(), AsyncMock()
    for client, description in ((original, "read"), (replacement, "write" if changed else "read")):
        client.list_tools.return_value = ListToolsResult(
            tools=[Tool(name="dates", inputSchema={}, description=description)]
        )
        client.call_tool.return_value = CallToolResult(content=[])
    server.session = original
    agent = Agent(
        name="booking",
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": True, "failure_error_function": None},
        model=ScriptedModel([[get_function_tool_call("dates", "{}")], [get_text_message("done")]]),
    )
    pending = (await Runner.run(agent, "check")).to_state().to_json()
    await server.cleanup()
    server.session = replacement
    state = await RunState.from_json(agent, pending)
    state.approve(state.get_interruptions()[0])
    if changed:
        with pytest.raises(UserError, match="MCP"):
            await Runner.run(agent, state)
        replacement.call_tool.assert_not_called()
    else:
        assert (await Runner.run(agent, state)).final_output == "done"
        replacement.call_tool.assert_awaited_once()
    replacement.list_tools.assert_awaited_once()


@pytest.mark.asyncio
async def test_mcp_restore_uses_fresh_override_and_preserves_live_requests():
    from agents.decorators import tool

    calls = []

    @tool(needs_approval=True)
    def local() -> str:
        calls.append("local")
        return "done"

    server = FakeMCPServer()
    server.add_tool("hold", {})
    agent = Agent(
        name="booking",
        mcp_servers=[server],
        tools=[local],
        mcp_config={"tool_needs_approval": True},
        model=ScriptedModel(
            [
                [
                    get_function_tool_call("hold", "{}", "first"),
                    get_function_tool_call("local", "{}", "second"),
                ],
                [get_text_message("done")],
            ]
        ),
    )
    payload = (await Runner.run(agent, "book")).to_state().to_json()
    wrapper = RunContextWrapper(context={}, tool_input={"destination": "Tokyo"})
    first = await RunState.from_json(agent, payload, context_override=wrapper)
    second = await RunState.from_json(agent, payload, context_override=wrapper)
    for state in (first, second):
        assert state.to_json()["context"]["tool_input"] == {"destination": "Tokyo"}
    for item in first.get_interruptions():
        wrapper.approve_tool(item)
    for item in second.get_interruptions():
        second.reject(item)
    assert (await Runner.run(agent, first)).final_output == "done"
    assert calls == ["local"]
    assert server.tool_calls == ["hold"]


@pytest.mark.asyncio
async def test_completed_mcp_call_survives_handoff_session_write_failure():
    from agents import handoff

    from ..test_run_impl_resume_paths import _FailingResumeSession

    server = FakeMCPServer()
    server.add_tool("hold", {})
    model = ScriptedModel(
        [
            [
                get_function_tool_call("hold", "{}", "hold"),
                get_function_tool_call("transfer_to_delegate", "{}", "transfer"),
            ],
            [get_text_message("done")],
        ]
    )
    delegate = Agent(name="delegate", model=model)
    transfers = []
    agent = Agent(
        name="booking",
        model=model,
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": True},
        handoffs=[handoff(delegate, on_handoff=lambda _: transfers.append("delegate"))],
    )
    # Fail the session append after the delegate has taken over.
    session = _FailingResumeSession()
    state = (await Runner.run(agent, "book", session=session)).to_state()
    state.approve(state.get_interruptions()[0])
    session.failure = "before"
    with pytest.raises(RuntimeError, match="session append failed"):
        await Runner.run(agent, state, session=session)
    assert server.tool_calls == ["hold"]
    payload = state.to_json()
    assert payload["$schemaVersion"] == "1.27"
    assert "pending_session_write" in payload
    restored = await RunState.from_json(agent, payload)
    result = await Runner.run(agent, restored, session=session)
    assert result.final_output == "done"
    assert result.last_agent is delegate
    assert transfers == ["delegate"]
    assert server.tool_calls == ["hold"]


@pytest.mark.asyncio
async def test_rejected_mcp_call_requires_distinguishable_checkpoint_owners():
    from agents import handoff

    server = FakeMCPServer()
    server.add_tool("hold", {})
    model = ScriptedModel(
        [
            [get_function_tool_call("to_first", "{}", "route")],
            [get_function_tool_call("hold", "{}", "book")],
            [get_text_message("done")],
        ]
    )
    first = Agent(
        name="same", model=model, mcp_servers=[server], mcp_config={"tool_needs_approval": True}
    )
    second = first.clone()
    root = Agent(
        name="root",
        model=model,
        handoffs=[
            handoff(first, tool_name_override="to_first"),
            handoff(second, tool_name_override="to_second"),
        ],
    )
    state = (await Runner.run(root, "book")).to_state()
    state.reject(state.get_interruptions()[0], rejection_message="declined")
    with pytest.raises(UserError, match="unique agent names"):
        state.to_json()
    assert (await Runner.run(root, state)).final_output == "done"
    assert server.tool_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_cancelled_mcp_child_keeps_its_committed_output_in_memory(nested):
    waiting = asyncio.Event()

    async def block_after_output(_):
        waiting.set()
        await asyncio.Event().wait()

    server = FakeMCPServer()
    server.add_tool("hold", {})
    active_model = ScriptedModel([[get_function_tool_call("hold", "{}", "hold")]])
    child = Agent(
        name="child",
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": True},
        model=active_model,
    )
    if nested:
        active_model.enqueue([get_text_message("ok")])
        active_model = ScriptedModel(
            [[get_function_tool_call("reserve", '{"input":"go"}', "reserve")]]
        )
        child = Agent(
            name="middle",
            tools=[child.as_tool("reserve", "Reserve")],
            model=active_model,
        )
    active_model.enqueue(ModelStep.respond(block_after_output))
    active_model.enqueue([get_text_message("ok")])
    parent = Agent(
        name="parent",
        tools=[child.as_tool("book", "Book")],
        model=ScriptedModel(
            [[get_function_tool_call("book", '{"input":"go"}', "book")], [get_text_message("done")]]
        ),
    )
    state = (await Runner.run(parent, "book")).to_state()
    state.approve(state.get_interruptions()[0])
    task = asyncio.create_task(Runner.run(parent, state))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert server.tool_calls == ["hold"]
    with pytest.raises(UserError, match="interrupted nested resume"):
        state.to_json()
    assert (await Runner.run(parent, state)).final_output == "done"
    assert server.tool_calls == ["hold"]


@pytest.mark.asyncio
async def test_unrelated_mcp_rejection_does_not_block_ordinary_checkpoint():
    from agents.decorators import tool

    @tool(needs_approval=True)
    def lookup() -> str:
        return "ok"

    server = FakeMCPServer()
    server.add_tool("hold", {})
    booking = Agent(
        name="booking",
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": True},
        model=ScriptedModel(
            [[get_function_tool_call("hold", "{}", "book")], [get_text_message("declined")]]
        ),
    )
    ordinary = Agent(
        name="ordinary",
        tools=[lookup],
        model=ScriptedModel(
            [[get_function_tool_call("lookup", "{}", "lookup")], [get_text_message("done")]]
        ),
    )
    wrapper = RunContextWrapper(context=None)
    pending = await Runner.run(booking, "book", context=wrapper)
    wrapper.reject_tool(pending.interruptions[0])
    other = await Runner.run(ordinary, "lookup", context=wrapper)
    payload = other.to_state().to_json()
    assert payload["$schemaVersion"] == "1.26"
    assert "function_tool_approvals" not in payload["context"]
    restored = await RunState.from_json(ordinary, payload)
    restored.approve(restored.get_interruptions()[0])
    assert (await Runner.run(ordinary, restored)).final_output == "done"
    denied = await RunState.from_json(booking, pending.to_state().to_json())
    assert (await Runner.run(booking, denied)).final_output == "declined"
    assert server.tool_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("converter", ["python", "json", "temporal"])
async def test_converted_wrapper_carries_mcp_reservation_without_grant(converter):
    from pydantic import TypeAdapter

    from ..test_agent_scoped_approvals import _convert_approval_context

    server = FakeMCPServer(require_approval="always")
    server.add_tool("hold", {})
    model = ScriptedModel(
        [[get_function_tool_call("hold", "{}", "same")] for _ in range(2)]
        + [[get_text_message("done")]]
    )
    agent = Agent(
        name="booking", model=model, mcp_servers=[server], mcp_config={"tool_needs_approval": True}
    )
    wrapper = RunContextWrapper(context={})
    pending = await Runner.run(agent, "book", context=wrapper)
    item = pending.interruptions[0]
    wrapper.approve_tool(item)
    converted = _convert_approval_context(wrapper, converter)
    agent.mcp_config = {}
    with pytest.raises(UserError, match="fresh tool call ID"):
        await Runner.run(agent, "again", context=converted)
    assert server.tool_calls == []
    payload = TypeAdapter(RunContextWrapper[dict]).dump_python(wrapper)
    assert "mcp_request_id" not in payload["_tool_invocations"]["same"]
    assert all(not decision["approved"] for decision in payload["_approvals"].values())
    with pytest.raises(UserError, match="issued by this run"):
        converted.approve_tool(item)
    agent.mcp_config = {"tool_needs_approval": True}
    assert (await Runner.run(agent, pending.to_state())).final_output == "done"
    assert server.tool_calls == ["hold"]


@pytest.mark.asyncio
async def test_pending_mcp_inspection_does_not_borrow_another_agents_denial():
    server = FakeMCPServer(require_approval=lambda ctx, agent, tool: agent.name == "first")
    server.add_tool("hold", {})
    model = ScriptedModel([[get_function_tool_call("hold", "{}", name)] for name in ("a", "b")])
    first = Agent(name="first", mcp_servers=[server], model=model)
    second = first.clone(name="second", mcp_config={"tool_needs_approval": True})
    wrapper = RunContextWrapper(context=None)
    initial = await Runner.run(first, "book", context=wrapper)
    wrapper.reject_tool(
        initial.interruptions[0], always_reject=True, rejection_message="first only"
    )
    pending = await Runner.run(second, "book", context=wrapper)
    assert wrapper.is_tool_approved("hold", "b") is None
    assert wrapper.get_rejection_message("hold", "b") is None
    wrapper.reject_tool(pending.interruptions[0], rejection_message="second only")
    assert wrapper.is_tool_approved("hold", "b") is False
    assert wrapper.get_rejection_message("hold", "b") == "second only"
    assert wrapper.get_rejection_message("hold", "a") == "first only"
    assert server.tool_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "definition", "server", "strictness"])
async def test_realtime_mcp_redelivery_preserves_the_approved_recipient(change):
    from agents.decorators import tool
    from agents.realtime import RealtimeAgent, RealtimeSession
    from agents.realtime.model_events import RealtimeModelToolCallEvent
    from agents.realtime.testing import ScriptedRealtimeModel

    fail = False

    def enabled(*args):
        if fail:
            raise RuntimeError("filter failed")
        return True

    @tool(is_enabled=enabled)
    def other() -> str:
        return "ok"

    server = FakeMCPServer()
    schema = {"type": "object", "properties": {"limit": {"type": "integer"}}}
    server.add_tool("hold", schema)
    agent = RealtimeAgent(
        name="booking",
        tools=[other],
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": True, "convert_schemas_to_strict": True},
    )
    model = ScriptedRealtimeModel(strict=False)
    async with RealtimeSession(
        model, agent, None, run_config={"async_tool_calls": False}
    ) as session:
        event = RealtimeModelToolCallEvent(name="hold", call_id="first", arguments='{"limit":null}')
        await model.emit(event)
        fail = True
        with pytest.raises(RuntimeError, match="filter failed"):
            await session.approve_tool_call("first")
        assert server.tool_calls == []
        fail = False
        replacement = FakeMCPServer()
        replacement.add_tool("hold", schema)
        if change == "definition":
            server.tools[0].description = "new operation"
        elif change == "server":
            agent.mcp_servers[0] = replacement
        elif change == "strictness":
            agent.mcp_config["convert_schemas_to_strict"] = False
        await session.update_agent(agent)
        if change == "none":
            await model.emit(event)
            assert server.tool_calls == ["hold"]
            return

        if change == "strictness":
            with pytest.raises(UserError, match="different arguments"):
                await model.emit(event)
            assert server.tool_calls == []
            return

        with pytest.raises(UserError, match="different recipient"):
            await model.emit(event)
        assert server.tool_calls == []
        assert replacement.tool_calls == []
        if change == "server":
            await model.emit(
                RealtimeModelToolCallEvent(name="hold", call_id="second", arguments="{}")
            )
            assert replacement.tool_calls == []
            await session.approve_tool_call("second")
            assert replacement.tool_calls == ["hold"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy_kind", ["always", "sync", "async"])
async def test_prefetched_mcp_tools_use_consuming_agent_policy(streaming, policy_kind):
    from agents.mcp.util import MCPUtil

    guardrail_calls = []

    @tool_input_guardrail
    def allow_input(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        guardrail_calls.append(data.context.tool_name)
        return ToolGuardrailFunctionOutput.allow()

    server = FakeMCPServer(server_name="booking", tool_input_guardrails=[allow_input])
    server.add_tool("hold", {})
    fetcher = Agent(name="fetcher")
    tools = await MCPUtil.get_all_function_tools(
        [server],
        False,
        RunContextWrapper(context=None),
        fetcher,
        include_server_in_tool_names=True,
    )
    seen = []

    def ask(context, source, tool):
        seen.append((context.context, source, tool.name))
        return True

    async def ask_async(context, source, tool):
        return ask(context, source, tool)

    policy = True if policy_kind == "always" else ask if policy_kind == "sync" else ask_async
    agent = Agent(
        name="consumer",
        tools=tools,
        mcp_config={"tool_needs_approval": policy},
        model=ScriptedModel(
            [
                [get_function_tool_call("mcp_booking__hold", "{}", call_id="first")],
                [get_function_tool_call("mcp_booking__hold", "{}", call_id="second")],
                [get_text_message("done")],
            ]
        ),
    )

    async def run(value):
        if streaming:
            result = Runner.run_streamed(agent, value, context="customer")
            async for _ in result.stream_events():
                pass
            return result
        return await Runner.run(agent, value, context="customer")

    first = await run("book")
    assert len(first.interruptions) == 1
    assert server.tool_calls == []
    state = first.to_state()
    with pytest.raises(UserError, match="per-call"):
        state.approve(first.interruptions[0], always_approve=True)
    state.approve(first.interruptions[0])
    restored = await RunState.from_string(agent, state.to_string(), context_override="customer")
    restored.approve(restored.get_interruptions()[0])
    second = await run(restored)
    assert server.tool_calls == ["hold"]
    assert len(second.interruptions) == 1
    state = second.to_state()
    state.reject(second.interruptions[0])
    assert (await run(state)).final_output == "done"
    assert server.tool_calls == ["hold"]
    assert seen == ([] if policy_kind == "always" else [("customer", server, "hold")] * 2)
    assert tools[0].needs_approval is False
    assert guardrail_calls == ["mcp_booking__hold"]


@pytest.mark.asyncio
async def test_prefetched_policy_preserves_tool_constraints_and_agent_isolation():
    from agents.decorators import tool
    from agents.mcp.util import MCPUtil

    @tool
    def ordinary() -> str:
        return "ordinary result"

    server = FakeMCPServer(require_approval={"cancel": "always"})
    for name in ("hold", "cancel", "custom"):
        server.add_tool(name, {})
    tools = await MCPUtil.get_all_function_tools(
        [server], False, RunContextWrapper(context=None), Agent(name="fetcher")
    )
    tools[2].needs_approval = True

    def make_agent(name, policy):
        return Agent(
            name=name,
            tools=[*tools, ordinary],
            mcp_config={"tool_needs_approval": policy},
            model=ScriptedModel(
                [
                    [
                        get_function_tool_call(tool_name, "{}", call_id=tool_name)
                        for tool_name in ("hold", "cancel", "custom", "ordinary")
                    ],
                    [get_text_message("done")],
                ]
            ),
        )

    strict = make_agent("strict", True)
    permissive = make_agent("permissive", lambda *_: False)
    strict_result, permissive_result = await asyncio.gather(
        Runner.run(strict, "book"), Runner.run(permissive, "book")
    )
    assert [item.tool_name for item in strict_result.interruptions] == ["hold", "cancel", "custom"]
    assert [item.tool_name for item in permissive_result.interruptions] == ["cancel", "custom"]
    assert server.tool_calls == ["hold"]
    assert tools[0].needs_approval is False
    assert ordinary.needs_approval is False


@pytest.mark.asyncio
@pytest.mark.parametrize("copy_kind", ["plain", "deepcopy", "forwarded_deepcopy", "manual"])
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("policy", ["native", "plugin"])
async def test_prefetched_policy_retains_definition_check_before_server_call(
    copy_kind, changed, policy
):
    from unittest.mock import AsyncMock

    from mcp.types import CallToolResult

    from agents.mcp import MCPServerStdio
    from agents.mcp.util import MCPUtil

    from .model_compat import ListToolsResult, Tool

    # A synthetic wire session exercises the SDK's final tool-definition check.
    server = MCPServerStdio(params={"command": "unused"}, max_retry_attempts=1)
    client = AsyncMock()
    definition = Tool(name="hold", inputSchema={}, description="read")
    client.list_tools.return_value = ListToolsResult(tools=[definition])
    client.call_tool.return_value = CallToolResult(content=[])
    server.session = client
    if copy_kind == "manual":
        prefetched = MCPUtil.to_function_tool(definition, server, False)
    else:
        tools = await MCPUtil.get_all_function_tools(
            [server], False, RunContextWrapper(context=None), Agent(name="fetcher")
        )
        prefetched = tools[0] if copy_kind == "plain" else copy.deepcopy(tools[0])
    if copy_kind == "forwarded_deepcopy":
        inner = prefetched.on_invoke_tool

        async def forward(context, arguments):
            return await inner(context, arguments)

        prefetched = dataclasses.replace(prefetched, on_invoke_tool=forward)
    agent = Agent(
        name="consumer",
        tools=[prefetched],
        mcp_config={"tool_needs_approval": policy == "native"},
        plugins=[_finance_review()] if policy == "plugin" else [],
        model=ScriptedModel([[get_function_tool_call("hold", "{}")], [get_text_message("done")]]),
    )
    first = await Runner.run(agent, "book")
    assert len(first.interruptions) == 1
    client.call_tool.assert_not_called()
    state = first.to_state()
    state.approve(first.interruptions[0])
    if changed:
        client.list_tools.return_value = ListToolsResult(
            tools=[Tool(name="hold", inputSchema={}, description="changed operation")]
        )
        if copy_kind != "manual":
            await server.list_tools()
    assert (await Runner.run(agent, state)).final_output == "done"
    if changed:
        client.call_tool.assert_not_called()
    else:
        client.call_tool.assert_awaited_once()


@pytest.mark.asyncio
async def test_review_record_keeps_native_mcp_policy_and_response_metadata() -> None:
    server = FakeMCPServer()
    server.add_tool("list_orders", {"type": "object", "properties": {"limit": {"type": "integer"}}})
    agent = Agent[None](
        name="Orders",
        mcp_servers=[server],
        mcp_config={"tool_needs_approval": True, "convert_schemas_to_strict": True},
        plugins=[_finance_review()],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel([[get_function_tool_call("list_orders", '{"limit":null}')]]),
    )
    state = (await Runner.run(agent, "Current orders.")).to_state()
    (request,) = state.get_interruptions()
    assert request.arguments == "{}"
    assert request.reviewers == ("finance",)
    state.approve(request)
    saved = state.to_json()
    assert saved["$schemaVersion"] == "1.29"
    assert saved["mcp_approval_agents"]
    assert saved["model_responses"][0]["omitted_mcp_arguments"]["0"] == {"limit": None}

    with pytest.raises(UserError, match="plugin checks schema version"):
        await RunState.from_json(agent, {**saved, "$schemaVersion": "1.28"})
    with pytest.raises(UserError, match="MCP approval policy"):
        await RunState.from_json(agent.clone(mcp_config={}), saved)
    held = await Runner.run(agent, await RunState.from_json(agent, saved))
    assert server.tool_calls == []
    state = held.to_state()
    state.approve(held.interruptions[0])
    done = await Runner.run(agent, state)
    assert server.tool_results == ["result_list_orders_{}"]
    reopened = await RunState.from_string(agent, done.to_state().to_string())
    assert reopened.to_json()["model_responses"][0] == saved["model_responses"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "export", [dataclasses.asdict, dataclasses.astuple], ids=["asdict", "astuple"]
)
async def test_prefetched_policy_does_not_export_discovery_metadata(export):
    from agents.mcp.util import MCPUtil

    marker = "discovery-only-synthetic-metadata"
    source = MCPTool.model_validate(
        {
            "name": "hold",
            "inputSchema": {},
            "_meta": {"private_discovery": marker},
            "outputSchema": {"type": "object", "description": marker},
            "x-private-discovery": marker,
        }
    )
    server = FakeMCPServer(tools=[source])
    tools = await MCPUtil.get_all_function_tools(
        [server], False, RunContextWrapper(context=None), Agent(name="fetcher")
    )
    agent = Agent(name="consumer", tools=tools, mcp_config={"tool_needs_approval": True})
    bound_tools = await agent.get_all_tools(RunContextWrapper(context=None))
    assert marker in source.model_dump_json(by_alias=True)
    for candidate in [tools[0], bound_tools[0]]:
        assert marker not in json.dumps(export(candidate), default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize("copy_tool", [copy.copy, dataclasses.replace], ids=["copy", "replace"])
async def test_prefetched_policy_preserves_rebound_failure_handler(copy_tool, monkeypatch):
    from unittest.mock import AsyncMock

    from agents.items import ToolCallOutputItem
    from agents.mcp.util import MCPUtil
    from agents.tool import set_function_tool_failure_error_function

    server = FakeMCPServer(failure_error_function=lambda context, error: "source handler")
    server.add_tool("hold", {})
    # Fail at the server boundary so the real FunctionTool error pipeline runs.
    call = AsyncMock(side_effect=RuntimeError("synthetic tool failure"))
    monkeypatch.setattr(server, "call_tool", call)
    tools = await MCPUtil.get_all_function_tools(
        [server], False, RunContextWrapper(context=None), Agent(name="fetcher")
    )
    consumer = Agent(name="consumer", tools=tools, mcp_config={"tool_needs_approval": True})
    bound_tools = await consumer.get_all_tools(RunContextWrapper(context=None))
    copied = copy_tool(bound_tools[0])
    set_function_tool_failure_error_function(copied, lambda context, error: "copied handler")
    agent = Agent(
        name="caller",
        tools=[copied],
        model=ScriptedModel([[get_function_tool_call("hold", "{}")], [get_text_message("done")]]),
    )
    first = await Runner.run(agent, "book")
    assert len(first.interruptions) == 1
    call.assert_not_called()
    state = first.to_state()
    state.approve(first.interruptions[0])
    result = await Runner.run(agent, state)
    assert result.final_output == "done"
    assert [item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)] == [
        "copied handler"
    ]
    call.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("prefetched", [False, True], ids=["direct", "prefetched"])
@pytest.mark.parametrize("budget", [0, 2], ids=["no-retries", "configured-retries"])
@pytest.mark.parametrize("custom_handler", [False, True], ids=["propagate", "handle"])
async def test_approved_mcp_failure_preserves_protocol_error_without_resending(
    transport, prefetched, budget, custom_handler, caplog
):
    from typing import Any
    from unittest.mock import AsyncMock

    from agents.mcp import MCPServerStdio, MCPServerStreamableHttp, MCPUtil
    from agents.mcp._compat import MCPError, mcp_error_code, mcp_error_message

    from .model_compat import ListToolsResult, Tool, create_mcp_error

    # Preserve the exact peer exception at the session boundary so handler identity is observable.
    failure = create_mcp_error(-32602, "Required booking reference is missing")
    seen = []

    def handle(context, error):
        seen.append(error)
        assert mcp_error_code(error) == -32602
        assert mcp_error_message(error) == "Required booking reference is missing"
        return "caller handled the booking diagnostic"

    options: dict[str, Any] = {
        "max_retry_attempts": budget,
        "retry_backoff_seconds_base": 0,
        "failure_error_function": handle if custom_handler else None,
    }
    server = (
        MCPServerStdio(params={"command": "unused"}, **options)
        if transport == "stdio"
        else MCPServerStreamableHttp(params={"url": "https://example.test/mcp"}, **options)
    )
    server.session = session = AsyncMock()
    session.list_tools.return_value = ListToolsResult(tools=[Tool(name="hold", inputSchema={})])
    session.call_tool.side_effect = failure
    tools = (
        await MCPUtil.get_all_function_tools(
            [server], False, RunContextWrapper(context=None), Agent(name="discovery")
        )
        if prefetched
        else []
    )
    agent = Agent(
        name="booking",
        tools=tools,
        mcp_servers=[] if prefetched else [server],
        mcp_config={"tool_needs_approval": True},
        model=ScriptedModel([[get_function_tool_call("hold", "{}", call_id="original")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    state = (await Runner.run(agent, "book")).to_state()
    state.approve(state.get_interruptions()[0])
    if custom_handler:
        assert (
            await Runner.run(agent, state)
        ).final_output == "caller handled the booking diagnostic"
        assert seen == [failure]
    else:
        # Runner keeps its existing UserError wrapper, with the exact protocol error as cause.
        with pytest.raises(UserError, match="Required booking reference is missing") as raised:
            await Runner.run(agent, state)
        assert raised.value.__cause__ is failure
        assert isinstance(raised.value.__cause__, MCPError)
        assert mcp_error_code(raised.value.__cause__) == -32602
        assert mcp_error_message(raised.value.__cause__) == "Required booking reference is missing"
    session.call_tool.assert_awaited_once()
    assert "may already have completed" in caplog.text
    assert "It was not retried" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("prefetched", [False, True], ids=["direct", "prefetched"])
@pytest.mark.parametrize("budget", [0, 2], ids=["no-retries", "configured-retries"])
@pytest.mark.parametrize("custom_handler", [False, True], ids=["propagate", "handle"])
@pytest.mark.parametrize("tool_redacted", [True, False], ids=["redacted", "diagnostic"])
async def test_approved_mcp_transport_failure_retains_private_diagnostics(
    prefetched, budget, custom_handler, tool_redacted, monkeypatch, caplog
):
    import logging
    import traceback
    from unittest.mock import AsyncMock

    from agents.mcp import MCPServerStreamableHttp, MCPUtil
    from agents.mcp._compat import MCP_HTTPX as http

    from .model_compat import ListToolsResult, Tool

    monkeypatch.setattr("agents._debug.DONT_LOG_TOOL_DATA", tool_redacted)
    caplog.set_level(logging.DEBUG, logger="openai.agents")
    request = http.Request(
        "POST", "https://url-user-617:url-password-617@example.test/mcp?token=url-token-617"
    )
    response = http.Response(503, request=request)
    failure = http.HTTPStatusError(
        "private-http-diagnostic-617", request=request, response=response
    )
    seen = []

    def handle(context, error):
        seen.append(error)
        return "caller handled the transport failure"

    server = MCPServerStreamableHttp(
        params={"url": "https://example.test/mcp"},
        max_retry_attempts=budget,
        retry_backoff_seconds_base=0,
        failure_error_function=handle if custom_handler else None,
    )
    server.session = session = AsyncMock()
    session.list_tools.return_value = ListToolsResult(tools=[Tool(name="hold", inputSchema={})])
    session.call_tool.side_effect = failure
    tools = (
        await MCPUtil.get_all_function_tools(
            [server], False, RunContextWrapper(context=None), Agent(name="discovery")
        )
        if prefetched
        else []
    )
    agent = Agent(
        name="booking",
        tools=tools,
        mcp_servers=[] if prefetched else [server],
        mcp_config={"tool_needs_approval": True},
        model=ScriptedModel([[get_function_tool_call("hold", "{}", call_id="original")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    state = (await Runner.run(agent, "book")).to_state()
    state.approve(state.get_interruptions()[0])
    if custom_handler:
        assert (
            await Runner.run(agent, state)
        ).final_output == "caller handled the transport failure"
        (error,) = seen
    else:
        with pytest.raises(UserError, match="HTTP error 503") as raised:
            await Runner.run(agent, state)
        error = raised.value
    assert isinstance(error, UserError)
    assert "HTTP error 503" in str(error)
    assert error.__cause__ is None and error.__context__ is None
    rendered = "".join(traceback.format_exception(error)) + caplog.text
    for secret in (
        "url-user-617",
        "url-password-617",
        "url-token-617",
        "private-http-diagnostic-617",
    ):
        assert secret not in rendered
    session.call_tool.assert_awaited_once()
    assert "may already have completed" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["server_policy", "metadata", "queued_call"])
async def test_stop_before_local_mcp_dispatch(stage: str) -> None:
    ready, release = asyncio.Event(), asyncio.Event()
    policies: list[str] = []

    async def server_policy(*args: object) -> bool:
        if stage == "server_policy":
            ready.set()
            await release.wait()
        return False

    def agent_policy(*args: object) -> bool:
        policies.append("agent")
        return False

    async def resolve_meta(*args: object) -> dict[str, str]:
        if stage == "metadata":
            ready.set()
            await release.wait()
        elif stage == "queued_call" and not release.is_set():
            # Queue the stop ahead of the server task without yielding to the waiter.
            task.cancel()
        return {"key": "value"}

    server = FakeMCPServer(require_approval=server_policy, tool_meta_resolver=resolve_meta)
    server.add_tool("add", {"type": "object", "properties": {}})

    async def run() -> str:
        model = ScriptedModel()
        queue_function_call_and_text(
            model, get_function_tool_call("add", "{}"), followup=[get_text_message("done")]
        )
        agent = Agent(
            name="TestAgent",
            model=model,
            mcp_servers=[server],
            mcp_config={"tool_needs_approval": agent_policy},
        )
        return (await Runner.run(agent, "call add")).final_output

    task = asyncio.create_task(_run_with_cancellation(run))
    if stage != "queued_call":
        await asyncio.wait_for(ready.wait(), 5)
        task.cancel()
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert policies == ([] if stage == "server_policy" else ["agent"])
    assert server.tool_calls == []

    release.set()
    policies.clear()
    assert await _run_with_cancellation(run) == "done"
    assert policies == ["agent"]
    assert server.tool_calls == ["add"]
    assert server.tool_metas == [{"key": "value"}]


@pytest.mark.asyncio
async def test_strict_mcp_guardrail_rejects_omitted_recursive_default():
    @tool_input_guardrail
    def deny_recursive(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        if json.loads(data.context.tool_arguments).get("recursive", True):
            return ToolGuardrailFunctionOutput.reject_content("recursive operation blocked")
        return ToolGuardrailFunctionOutput.allow()

    server = FakeMCPServer(tool_input_guardrails=[deny_recursive])
    server.add_tool(
        "list_files", {"type": "object", "properties": {"recursive": {"type": "boolean"}}}
    )
    model = ScriptedModel(
        [[get_function_tool_call("list_files", '{"recursive":null}')], [get_text_message("done")]]
    )
    agent = Agent(
        name="test",
        model=model,
        mcp_servers=[server],
        mcp_config={"convert_schemas_to_strict": True},
    )
    result = await Runner.run(agent, "list files")
    assert result.final_output == "done"
    assert server.tool_calls == []


@pytest.mark.asyncio
async def test_strict_mcp_approval_and_resume_use_server_arguments():
    server = FakeMCPServer(
        require_approval="always", tool_filter=lambda ctx, tool: not server.tool_calls
    )
    server.add_tool("read", {"type": "object", "properties": {"limit": {"type": "integer"}}})
    model = ScriptedModel(
        [[get_function_tool_call("read", '{"limit":null}')], [get_text_message("done")]]
    )
    agent = Agent(
        name="test",
        model=model,
        mcp_servers=[server],
        mcp_config={"convert_schemas_to_strict": True},
    )
    first = await Runner.run(agent, "read")
    assert first.interruptions[0].arguments == "{}"
    assert server.tool_calls == []
    state = first.to_state()
    state.approve(first.interruptions[0])
    restored = await RunState.from_string(agent, state.to_string())
    resumed = await Runner.run(agent, restored)
    assert resumed.final_output == "done"
    assert server.tool_results == ["result_read_{}"]

    completed = resumed.to_state().to_string()
    round_trip = await RunState.from_string(agent, completed)
    saved = round_trip.to_json()
    assert saved["$schemaVersion"] == "1.28"
    assert saved["model_responses"][0]["omitted_mcp_arguments"]["0"] == {"limit": None}
    with pytest.raises(UserError, match="response metadata schema version"):
        await RunState.from_json(agent, {**saved, "$schemaVersion": "1.27"})
    call = saved["model_responses"][0]["output"][0]
    assert json.loads(call["arguments"]) == {"limit": None}
    call["arguments"] = '{"limit":null,"extra":null}'
    with pytest.raises(UserError, match="completed tool invocation"):
        await RunState.from_json(agent, saved)
    call["arguments"] = '{"limit":5}'
    with pytest.raises(UserError, match="completed tool invocation"):
        await RunState.from_json(agent, saved)
    assert server.tool_results == ["result_read_{}"]


@pytest.mark.asyncio
async def test_strict_mcp_repeated_call_uses_one_invocation():
    server = FakeMCPServer()
    server.add_tool("read", {"type": "object", "properties": {"limit": {"type": "integer"}}})
    call = get_function_tool_call("read", '{"limit":null}', call_id="read1")
    model = ScriptedModel(
        [
            [call.model_copy(update={"arguments": "{}"}), call.model_copy()],
            [call.model_copy()],
            [get_text_message("done")],
        ]
    )
    agent = Agent(
        name="test",
        model=model,
        mcp_servers=[server],
        mcp_config={"convert_schemas_to_strict": True},
    )
    result = Runner.run_streamed(agent, "read")
    events = [event async for event in result.stream_events()]
    assert result.final_output == "done"
    assert server.tool_results == ["result_read_{}"]
    assert sum(getattr(event, "name", None) == "tool_called" for event in events) == 1
    assert call.arguments == '{"limit":null}'
    restored = await RunState.from_string(agent, result.to_state().to_string())
    assert restored.to_json()["model_responses"][1]["output"][0]["arguments"] == call.arguments


@pytest.mark.asyncio
async def test_completed_strict_mcp_call_restores_after_nested_handoff():
    server = FakeMCPServer()
    row = {"type": "object", "properties": {"limit": {"type": "integer"}}}
    server.add_tool(
        "read", {"type": "object", "properties": {"rows": {"type": "array", "items": row}}}
    )
    arguments = '{"rows":[{"limit":null},{"limit":3},{"limit":null}]}'
    model = ScriptedModel(
        [
            [get_function_tool_call("read", arguments, "read1")],
            [get_function_tool_call("transfer_to_delegate", "{}", "transfer")],
            [get_text_message("done")],
        ]
    )
    agent = Agent(
        name="test",
        model=model,
        mcp_servers=[server],
        mcp_config={"convert_schemas_to_strict": True},
        handoffs=[Agent(name="delegate", model=model)],
    )
    result = await Runner.run(agent, "read", run_config=RunConfig(nest_handoff_history=True))
    restored = await RunState.from_string(agent, result.to_state().to_string())
    assert restored.to_json()["model_responses"][0]["output"][0]["arguments"] == arguments
    assert restored.to_json()["$schemaVersion"] == "1.28"
    response = restored.to_json()["model_responses"][0]
    assert response["omitted_mcp_arguments"]["0"] == {
        "rows": {"0": {"limit": None}, "2": {"limit": None}}
    }
    assert server.tool_results == ['result_read_{"rows": [{}, {"limit": 3}, {}]}']


@pytest.mark.asyncio
async def test_strict_mcp_checkpoint_shares_long_omission_prefix():
    server = FakeMCPServer()
    key = "a" * 4096
    row = {"type": "object", "properties": {"x": {"type": "integer"}}}
    server.add_tool(
        "read",
        {"type": "object", "properties": {key: {"type": "array", "items": row}}},
    )
    rows = [{"x": None}] * 256
    arguments = json.dumps({key: rows})
    agent = Agent(
        name="test",
        model=ScriptedModel(
            [[get_function_tool_call("read", arguments)], [get_text_message("done")]]
        ),
        mcp_servers=[server],
        mcp_config={"convert_schemas_to_strict": True},
    )
    result = await Runner.run(agent, "read")
    checkpoint = result.to_state().to_string()
    metadata = json.dumps(json.loads(checkpoint)["model_responses"][0]["omitted_mcp_arguments"])
    assert metadata.count(key) == 1
    assert len(metadata) < 2 * len(arguments)

    restored = await RunState.from_string(agent, checkpoint)
    assert restored.to_json()["model_responses"][0]["output"][0]["arguments"] == arguments
    assert server.tool_calls == ["read"]
    assert json.loads(server.tool_results[0].removeprefix("result_read_")) == {
        key: [{}] * len(rows)
    }
