"""Exercise private Guardian requests through the public actor and MCP adapter."""

import asyncio
import json

import pytest

from openai_agents.codex import (
    Agent,
    GuardianAssessment,
    RunError,
    RunHooks,
    SQLiteSessionStorage,
    ToolCallOutputItem,
)
from openai_agents.codex.extensions.mcp import mcp_tools

from . import test_function_tool
from .test_mcp_tools import ScriptedServer

# Use the same Code Mode fixture as the function tool tests.
code_mode_agent = test_function_tool.greeting_agent

PRIVATE = "private_guardian_rationale_7039"
ORIGINAL = "Change only the selected ledger row; never increase its count above fifty."
CURRENT = "Apply the next permitted change to the selected ledger row."
SUMMARY = "encrypted-ledger-summary"


def actor_requests(model):
    return [
        r
        for r in model.requests
        if r.get("client_metadata", {}).get("x-openai-subagent") != "guardian"
    ]


def plan(request):
    assert request["client_metadata"]["x-openai-subagent"] == "guardian"
    texts = [
        part["text"]
        for item in request["input"]
        if item.get("type") == "message"
        for part in item.get("content", [])
        if "text" in part
    ]
    marker = texts.index("Planned action JSON:\n")
    return json.loads(texts[marker + 1])


def verdict(child, allow=True):
    child.reply(
        json.dumps(
            {
                "outcome": "allow" if allow else "deny",
                "risk_level": "low" if allow else "high",
                "user_authorization": "high",
                "rationale": PRIVATE,
            }
        )
    )
    child._replies[-1] = child._replies[-1].replace(b'"resp_', b'"resp_guardian_private_')


class Watch(RunHooks):
    def __init__(self):
        self.visible = []

    async def on_model_request(self, _context, _agent, request):
        self.visible.append(repr(request))

    async def on_model_response(self, _context, _agent, response):
        self.visible.append(repr(response))


async def invoke(agent, prompt, stream, watch, visible, **options):
    if stream:
        async with agent.stream(prompt, hooks=watch, **options) as output:
            async for event in output:
                assert not isinstance(event, GuardianAssessment)
                visible.append(repr(event))
            result = await output.get_final_result()
    else:
        result = await agent.run(prompt, hooks=watch, **options)
    visible.extend([repr(result), result.state.to_json()])
    return result


async def ledger_tool(server, *, needs_approval=False, guardian=None):
    (tool,) = await mcp_tools(
        server,
        server_name="ledger",
        allowed_tools={"lookup"},
        max_output_chars=500,
        needs_approval=needs_approval,
        guardian=guardian,
    )
    tool.input_transform = lambda arguments: {"count": arguments["count"] + 10}
    return tool


def assert_private(model, watch, visible, tmp_path):
    public = repr([actor_requests(model), watch.visible, visible])
    markers = {
        PRIVATE,
        "resp_guardian_private_",
        "APPROVAL REQUEST START",
        "<guardian_tool_descriptions>",
    }
    # Codex shares the actor's session ID with its private child threads.
    reviewers = [r["client_metadata"] for r in model.subagent().requests]
    assert len({r["thread_id"] for r in reviewers}) == len(reviewers)
    for metadata in reviewers:
        markers.update((metadata["thread_id"], metadata["turn_id"]))
    stored = [path.read_bytes() for path in tmp_path.glob("*.db*") if path.is_file()]
    assert stored
    for marker in markers:
        assert marker not in public
        assert all(marker.encode() not in data for data in stored)


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("decision", ["allow", "guardian-deny", "app-veto", "skip-veto"])
def test_mcp_guardian_and_application_consent(mock_model, tmp_path, stream, decision):
    child = mock_model.subagent()
    veto = decision in ("app-veto", "skip-veto")
    if not veto:
        verdict(child, decision == "allow")
    mock_model.call("mcp_6_ledger_lookup", {"count": 2}, call_id="change")
    mock_model.reply("Settled.")
    watch, visible, approvals = Watch(), [], []

    async def run():
        server = ScriptedServer()

        def approve(request):
            approvals.append(request.details["arguments"])
            return not veto

        agent = Agent(
            model="fixture",
            guardian=True,
            subagents=False,
            tool_mode="direct",
            tools=[
                await ledger_tool(
                    server,
                    needs_approval=True,
                    guardian={"lookup": False} if decision == "skip-veto" else None,
                )
            ],
            approval_handler=approve,
        )
        result = await invoke(
            agent,
            ORIGINAL,
            stream,
            watch,
            visible,
            environment=None,
            storage=SQLiteSessionStorage(tmp_path / "consent.db"),
        )
        assert result.final_output == "Settled."
        (outcome,) = [item for item in result.new_items if isinstance(item, ToolCallOutputItem)]
        assert outcome.call_id == "change" and outcome.success is (decision == "allow")
        assert server.calls == ([("lookup", {"count": 12})] if decision == "allow" else [])

    asyncio.run(asyncio.wait_for(run(), 30))
    assert approvals == [{"count": 12}]
    assert len(child.requests) == (0 if veto else 1)
    if child.requests:
        planned = plan(child.requests[0])
        assert (planned["server"], planned["tool_name"], planned["arguments"]) == (
            "ledger",
            "lookup",
            {"count": 12},
        )
        assert ORIGINAL in json.dumps(child.requests[0])
    assert_private(mock_model, watch, visible, tmp_path)


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_handoff_compaction_and_sqlite_reopen_preserve_mcp_review(
    mock_model,
    tmp_path,
    stream,
):
    child = mock_model.subagent()
    verdict(child)
    verdict(child)
    mock_model.call("transfer_to_receiver", {})
    mock_model.call("mcp_6_ledger_lookup", {"count": 1}, call_id="first")
    mock_model.reply("First saved.")
    mock_model.respond({"type": "compaction", "encrypted_content": SUMMARY})
    mock_model.call("mcp_6_ledger_lookup", {"count": 2}, call_id="second")
    mock_model.reply("Second saved.")
    mock_model.reply("Confirmed without another write.")
    watch, visible = Watch(), []
    database = tmp_path / "ledger.db"

    async def run():
        server = ScriptedServer()
        receiver = Agent(
            model="fixture",
            name="Receiver",
            guardian=True,
            subagents=False,
            tool_mode="direct",
            tools=[await ledger_tool(server)],
        )
        sender = Agent(
            model="fixture",
            subagents=False,
            tool_mode="direct",
            handoffs=[receiver],
        )
        first = await invoke(
            sender,
            ORIGINAL,
            stream,
            watch,
            visible,
            environment=None,
            storage=SQLiteSessionStorage(database),
        )
        async with receiver.session(
            environment=None,
            storage=SQLiteSessionStorage(database),
            session_id=first.session_id,
        ) as session:
            await session.compact()
            state = session.snapshot()
            assert state is not None and SUMMARY in state.to_json()
        second = await invoke(
            receiver,
            CURRENT,
            stream,
            watch,
            visible,
            environment=None,
            storage=SQLiteSessionStorage(database),
            session_id=first.session_id,
        )
        await invoke(
            receiver,
            "Confirm without changing anything.",
            stream,
            watch,
            visible,
            environment=None,
            storage=SQLiteSessionStorage(database),
            session_id=second.session_id,
        )
        assert server.calls == [("lookup", {"count": 11}), ("lookup", {"count": 12})]

    asyncio.run(asyncio.wait_for(run(), 30))
    assert len(child.requests) == 2
    assert [plan(request)["arguments"] for request in child.requests] == [
        {"count": 11},
        {"count": 12},
    ]
    for request in child.requests:
        planned = plan(request)
        assert (planned["server"], planned["tool_name"]) == ("ledger", "lookup")
        assert ORIGINAL in json.dumps(request)
    assert CURRENT in json.dumps(child.requests[-1])
    resumed = next(r for r in actor_requests(mock_model) if CURRENT in json.dumps(r))
    assert any(item.get("encrypted_content") == SUMMARY for item in resumed["input"])
    assert_private(mock_model, watch, visible, tmp_path)


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_guardian_reviews_code_mode_calls_independently(
    mock_model, tmp_path, stream, code_mode_agent
):
    child = mock_model.subagent()
    verdict(child, False)
    verdict(child)
    mock_model.respond(
        {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": "batch",
            "input": """
                text(await tools.mcp_4_west_lookup({count: 1}));
                text(await tools.mcp_4_east_lookup({count: 1}));
                text(await tools.mcp_4_east_hidden({}));
            """,
        }
    )
    mock_model.reply("Done.")
    watch, visible = Watch(), []

    async def run():
        west, east = ScriptedServer(), ScriptedServer()
        options = {"max_output_chars": 500, "result_format": "mcp"}
        west_tools = await mcp_tools(west, server_name="west", allowed_tools={"lookup"}, **options)
        east_tools = await mcp_tools(
            east,
            server_name="east",
            allowed_tools={"lookup", "hidden"},
            guardian={"lookup": True, "hidden": False},
            **options,
        )
        agent = Agent(model=code_mode_agent.model, guardian=True, tools=[*west_tools, *east_tools])
        await invoke(
            agent,
            ORIGINAL,
            stream,
            watch,
            visible,
            environment=None,
            storage=SQLiteSessionStorage(tmp_path / "batch.db"),
        )
        assert west.calls == []
        assert east.calls == [("lookup", {"count": 1}), ("hidden", {})]

    asyncio.run(asyncio.wait_for(run(), 30))
    assert [(p["server"], p["tool_name"], p["arguments"]) for p in map(plan, child.requests)] == [
        ("west", "lookup", {"count": 1}),
        ("east", "lookup", {"count": 1}),
    ]
    assert PRIVATE not in json.dumps(child.requests[1])
    assert all(not request.get("tools") for request in child.requests)
    assert_private(mock_model, watch, visible, tmp_path)


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_missing_or_invalid_consent_never_dispatches(mock_model, tmp_path, stream):
    child = mock_model.subagent()
    child.reply(PRIVATE + " invalid verdict")
    mock_model.call("mcp_6_ledger_lookup", {"count": 1})
    mock_model.call("mcp_6_ledger_hidden", {})
    mock_model.reply("No changes.")
    watch, visible = Watch(), []

    async def run():
        server = ScriptedServer()
        (lookup,) = await mcp_tools(
            server, server_name="ledger", allowed_tools={"lookup"}, max_output_chars=500
        )
        (hidden,) = await mcp_tools(
            server,
            server_name="ledger",
            allowed_tools={"hidden"},
            max_output_chars=500,
            guardian={"hidden": False},
            needs_approval=True,
        )
        agent = Agent(model="fixture", guardian=True, tool_mode="direct", tools=[lookup, hidden])
        result = await invoke(
            agent,
            ORIGINAL,
            stream,
            watch,
            visible,
            environment=None,
            storage=SQLiteSessionStorage(tmp_path / "failures.db"),
        )
        assert [x.success for x in result.new_items if isinstance(x, ToolCallOutputItem)] == [
            False,
            False,
        ]
        assert server.calls == []

    asyncio.run(asyncio.wait_for(run(), 30))
    assert [plan(req)["tool_name"] for req in child.requests] == ["lookup"]
    assert_private(mock_model, watch, visible, tmp_path)


def test_guardian_requires_current_mcp_policy_on_resume(mock_model, tmp_path):
    mock_model.reply("Ready.")
    watch, visible = Watch(), []

    async def run():
        server = ScriptedServer()
        storage = SQLiteSessionStorage(tmp_path / "policy.db")
        options = {"server_name": "ledger", "allowed_tools": {"lookup"}, "max_output_chars": 500}
        required = await mcp_tools(server, guardian={"lookup": True}, **options)
        with pytest.raises(ValueError, match="guardian=True"):
            await Agent(model="fixture", tools=[*required]).run(ORIGINAL, environment=None)
        agent = Agent(model="fixture", tools=[*required], guardian=True)
        first = await invoke(
            agent, ORIGINAL, False, watch, visible, environment=None, storage=storage
        )
        agent.tools = [*await mcp_tools(server, guardian={"lookup": False}, **options)]
        with pytest.raises(RunError, match="mcp_6_ledger_lookup.guardian"):
            await agent.run(CURRENT, environment=None, storage=storage, session_id=first.session_id)
        assert server.calls == []

    asyncio.run(asyncio.wait_for(run(), 30))
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("guardian", [{"unknown": False}, {"lookup": 0}])
def test_guardian_overrides_require_allowed_names_and_booleans(guardian):
    server = ScriptedServer()
    with pytest.raises(ValueError, match="guardian"):
        asyncio.run(
            mcp_tools(
                server,
                server_name="ledger",
                allowed_tools={"lookup"},
                max_output_chars=500,
                guardian=guardian,
            )
        )
    assert server.listings == 0


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("during", ["hook", "transport"])
def test_correction_after_allow_revokes_pending_write(mock_model, stream, during):
    child = mock_model.subagent()
    verdict(child)
    mock_model.call("mcp_6_ledger_lookup", {"count": 2})
    mock_model.reply("Stopped.")
    verdict(child)
    mock_model.call("mcp_6_ledger_lookup", {"count": 3})
    mock_model.reply("Saved.")

    async def run():
        class WaitingServer(ScriptedServer):
            async def call_tool(self, tool_name, arguments, meta=None, *, _dispatch_check=None):
                if during == "transport" and arguments["count"] == 12:
                    turn_id = session.active_turn_id
                    assert turn_id is not None
                    await session.steer("Stop. Do not write.", turn_id=turn_id)
                return await super().call_tool(
                    tool_name, arguments, meta, _dispatch_check=_dispatch_check
                )

        class Correct(RunHooks):
            async def on_tool_start(self, _context, _agent, call):
                if during == "hook" and call.arguments["count"] == 12:
                    await session.steer("Stop. Do not write.", turn_id=call.turn_id)

        server = WaitingServer()
        agent = Agent(
            model="fixture", guardian=True, tool_mode="direct", tools=[await ledger_tool(server)]
        )

        async def turn(prompt):
            if not stream:
                return await session.run(prompt)
            async with session.stream(prompt) as output:
                async for _ in output:
                    pass
                return await output.get_final_result()

        async with agent.session(environment=None, hooks=Correct()) as session:
            result = await turn(ORIGINAL)
            assert server.calls == []
            assert result.final_output == "Stopped."
            assert "Stop. Do not write." in result.state.to_json()
            # A local revocation leaves the live connection available for a new decision.
            await turn(CURRENT)
            assert server.calls == [("lookup", {"count": 13})]
            assert server.listings == 1

    asyncio.run(asyncio.wait_for(run(), 30))
    assert len(child.requests) == 2


def test_model_steps_keep_plain_mcp_tools_but_reject_required_reviews(mock_model):
    from openai_agents.experimental.model_steps import run_model_step, use_model_steps

    mock_model.call("mcp_6_ledger_lookup", {"count": 1})
    mock_model.reply("Saved.")

    async def run():
        server = ScriptedServer()
        options = {"server_name": "ledger", "allowed_tools": {"lookup"}, "max_output_chars": 500}
        with use_model_steps(run_model_step):
            agent = Agent(model="fixture", tools=[*await mcp_tools(server, **options)])
            await agent.run(ORIGINAL, environment=None)
            agent.tools = [*await mcp_tools(server, guardian={"lookup": True}, **options)]
            with pytest.raises(RunError, match="polic|[Gg]uardian"):
                await agent.run(CURRENT, environment=None)
        assert server.calls == [("lookup", {"count": 1})]

    asyncio.run(asyncio.wait_for(run(), 30))
