from __future__ import annotations

import asyncio
import inspect
import json
import threading
from dataclasses import asdict, fields, replace
from functools import wraps
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from openai_agents.codex import (
    Agent,
    ConversationState,
    Engine,
    FunctionTool,
    ToolCallOutputItem,
    function_tool,
)
from openai_agents.codex.engine import _prepare_session
from openai_agents.codex.tool import tool
from openai_agents.experimental._step_context import defer_context
from openai_agents.experimental.model_steps import run_model_step, use_model_steps


class LineItem(BaseModel):
    price: int
    quantity: int


def test_model_sees_the_signature_and_receives_the_result(mock_model, workspace):
    @tool
    def quote(items: list[LineItem], /, *, shipping: int = 5) -> dict[str, int]:
        """Calculate the total price.

        Args:
            items: Products in the cart.
        """
        return {"total": sum(item.price * item.quantity for item in items) + shipping}

    mock_model.call("quote", {"items": [{"price": 10, "quantity": 2}]})
    mock_model.reply("It costs 25.")
    agent = Agent(model="gpt-5.4", tools=[quote])
    asyncio.run(agent.run("Price my cart.", workspace=workspace))

    first, second = mock_model.requests
    spec = next(t for t in first["tools"] if t.get("name") == "quote")
    assert spec["description"] == "Calculate the total price."
    params = spec["parameters"]
    assert params["required"] == ["items"]
    assert params["properties"]["items"]["type"] == "array"
    assert params["properties"]["items"]["description"] == "Products in the cart."
    assert params["properties"]["shipping"]["type"] == "integer"
    output = next(i["output"] for i in second["input"] if i["type"] == "function_call_output")
    assert json.loads(output) == {"total": 25}


@pytest.fixture
def greeting_agent():
    @function_tool(name_override="welcome")
    async def greet(name: str) -> str:
        """Welcome a guest by name."""
        return f"Hello, {name}!"

    return Agent(model="gpt-6-sol", tools=[greet])


def test_code_mode_can_call_an_async_tool_by_its_public_name(mock_model, workspace, greeting_agent):
    greeting_agent = replace(greeting_agent, tool_mode="codex")
    mock_model.respond(
        {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": "call_welcome",
            "input": 'text(await tools.welcome({name: "Jo"}))',
        }
    )
    mock_model.reply("Done.")
    result = asyncio.run(greeting_agent.run("Welcome Jo.", workspace=workspace))
    assert any(
        isinstance(item, ToolCallOutputItem) and item.output == "Hello, Jo!"
        for item in result.new_items
    )


def test_code_mode_returns_objects_only_for_opted_in_mcp_tools(
    mock_model, workspace, greeting_agent
):
    from openai_agents.codex import local_sandbox
    from openai_agents.codex.extensions.mcp import mcp_tool_outcome, mcp_tools

    from .test_sandbox_mcp import _PEER, server_for

    (workspace / "peer.py").write_text(_PEER)

    async def run():
        async with local_sandbox(workspace) as box, server_for(box, "structured") as server:
            options = {"allowed_tools": {"lookup"}, "max_output_chars": 1024}
            (original,) = await mcp_tools(server, server_name="original", **options)
            (typed,) = await mcp_tools(
                server, server_name="typed", result_format="mcp", needs_approval=True, **options
            )
            approvals = iter([False, True])
            agent = replace(
                greeting_agent,
                tool_mode="codex",
                tools=[original, typed],
                approval_handler=lambda _: next(approvals),
            )
            mock_model.respond(
                {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "call_id": "read",
                    "input": f"""
                        const original = await tools.{original.name}({{}});
                        const denied = await tools.{typed.name}({{}});
                        const typed = await tools.{typed.name}({{}});
                        text([typeof original, denied, typeof typed, typed.content[0].type,
                            typed.content[0].text, typed.structuredContent.count,
                            typed.isError, "_meta" in typed].join("|"));
                    """,
                }
            )
            mock_model.reply("Done.")
            result = await agent.run("Look up.", environment=box)
            outputs = [item for item in result.new_items if isinstance(item, ToolCallOutputItem)]
            assert [mcp_tool_outcome(item).mcp_is_error for item in outputs[:3]] == [
                True,
                None,
                True,
            ]
            assert len((workspace / "calls").read_text().splitlines()) == 2
            assert "hidden-transport-data" not in result.state.to_json()

    asyncio.run(run())
    output = next(
        i["output"]
        for i in mock_model.requests[-1]["input"]
        if i["type"] == "custom_tool_call_output"
    )
    assert "string|Rejected by application|object|text|worker result|3|true|false" in str(output)


@pytest.fixture
def step_greeting_agent(greeting_agent):
    async def welcome(arguments):
        return f"Hello, {arguments['name']}!"

    # Model steps require a plain async handler.
    tool = replace(greeting_agent.tools[0], handler=welcome)
    return replace(greeting_agent, tools=[tool], subagents=False)


def test_model_steps_advertise_functions_directly_on_code_mode_models(
    mock_model, step_greeting_agent
):
    mock_model.respond(
        {
            "type": "function_call",
            "namespace": "functions",
            "name": "welcome",
            "arguments": '{"name": "Jo"}',
            "call_id": "call_welcome",
        }
    )
    mock_model.reply("Done.")
    with use_model_steps(run_model_step):
        result = asyncio.run(step_greeting_agent.run("Welcome Jo."))

    # A scripted response can request a function even when the request omits it.
    first, resumed = mock_model.requests
    for request in (first, resumed):
        (catalog,) = [item for item in request["input"] if item["type"] == "additional_tools"]
        (namespace,) = catalog["tools"]
        assert namespace["name"] == "functions"
        (spec,) = namespace["tools"]
        assert (spec["type"], spec["name"]) == ("function", "welcome")
        assert spec["parameters"]["properties"]["name"]["type"] == "string"
    assert any(item.get("output") == "Hello, Jo!" for item in resumed["input"])

    async def reopen():
        async with step_greeting_agent.session(state=result.state, environment=None) as session:
            assert session.snapshot().thread_id == result.state.thread_id

    asyncio.run(reopen())
    assert len(mock_model.requests) == 2


def test_model_steps_reopen_alpha4_code_mode_context(mock_model, step_greeting_agent):
    agent = replace(step_greeting_agent, instructions="Greet the user.")
    mock_model.reply("Hello!")
    with use_model_steps(run_model_step):
        result = asyncio.run(agent.run("Hi."))

    assert "<skills_instructions>" not in json.dumps(mock_model.requests[0]["input"])

    async def restore():
        # Render the alpha.4 prefix locally because its hash covers host-specific context.
        state = ConversationState.from_json(result.state.to_json())
        start, *rest = state["items"]
        user = next(row for row in rest if row["type"] == "response_item")
        params, _ = _prepare_session(agent, None, None)
        async with Engine() as engine:
            context = await engine._request(
                "model_step",
                {
                    "agent": params,
                    "input": {"kind": "context", "direct_functions": False},
                    "history": {
                        "thread_id": state.thread_id,
                        "context_window": state["_step_context"]["window"],
                        "items": [start, user],
                    },
                },
            )
        prefix = context["items"]
        assert prefix[2]["payload"]["content"][0]["text"] == agent.instructions
        # Both the developer message and the world state contribute to the saved hash.
        skills = prefix[-2]["payload"]["state"]["host_skills"]["body"]
        assert skills and "skill-creator/SKILL.md" in skills
        assert any(
            part["text"] == f"<skills_instructions>{skills}</skills_instructions>"
            for row in prefix[2:-2]
            for part in row["payload"]["content"]
        )
        state.update(version=1, items=[*prefix, *rest])
        defer_context(state)
        del state["_step_context"]["direct_functions"]
        async with agent.session(state=state, environment=None) as session:
            snapshot = session.snapshot()
            assert snapshot.thread_id == result.state.thread_id
            assert snapshot["items"] == [*prefix, *rest]

    asyncio.run(restore())
    assert len(mock_model.requests) == 1


def test_strict_activity_tools_keep_their_schema_and_reopen(mock_model, step_greeting_agent):
    from openai_agents.classic import FunctionTool as ClassicTool
    from openai_agents.codex import RunError

    invoked = []

    async def schedule(ctx, arguments):
        invoked.append(ctx.tool_call_id)
        return json.loads(arguments)["name"]

    (function,) = step_greeting_agent.tools
    strict = ClassicTool(
        name=function.name,
        description=function.description,
        params_json_schema=function.parameters,
        on_invoke_tool=schedule,
    )
    agent = replace(step_greeting_agent, tools=[strict])
    mock_model.call("welcome", {}, call_id="missing")
    mock_model.call("welcome", {"name": "Jo"}, call_id="corrected")
    mock_model.reply("Done.")
    with use_model_steps(run_model_step):
        result = asyncio.run(agent.run("Welcome Jo."))

    assert invoked == ["corrected"]
    for request in mock_model.requests:
        (catalog,) = [item for item in request["input"] if item["type"] == "additional_tools"]
        (namespace,) = catalog["tools"]
        (spec,) = namespace["tools"]
        assert spec["strict"] is True
        assert spec["parameters"]["required"] == ["name"]
    outputs = [item for item in result.items if item.type == "tool_call_output"]
    assert [(item.call_id, item.success) for item in outputs] == [
        ("missing", False),
        ("corrected", True),
    ]

    async def reopen():
        matching = replace(function, parameters=strict.params_json_schema)
        native = replace(step_greeting_agent, tools=[matching])
        async with native.session(state=result.state, environment=None) as session:
            assert session.snapshot().thread_id == result.state.thread_id
        changed = replace(native, tools=[replace(matching, description="Changed")])
        with pytest.raises(RunError, match="reproduced"):
            async with changed.session(state=result.state, environment=None):
                pytest.fail("Changed declarations must invalidate the snapshot.")

    asyncio.run(reopen())
    assert len(mock_model.requests) == 3


def test_code_mode_can_discover_and_call_a_deferred_function(mock_model, greeting_agent):
    greeting_agent = replace(greeting_agent, tool_mode="codex")

    @function_tool(defer_loading=True)
    def translate_greeting(target_language: str) -> str:
        """Translate a greeting."""
        return f"Greeting in {target_language}"

    greeting_agent.tools.append(translate_greeting)
    mock_model.respond(
        {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": "translate",
            "input": """
                const match = ALL_TOOLS.find(t => t.description.includes("Translate a greeting"));
                text(match.description);
                text(await tools[match.name]({target_language: "French"}));
            """,
        }
    )
    mock_model.reply("Done.")
    asyncio.run(greeting_agent.run("Say hello in French.", environment=None))

    first, second = mock_model.requests
    initial = json.dumps(first)
    assert "Welcome a guest by name." in initial
    assert "Translate a greeting." not in initial
    assert "target_language" not in initial
    output = next(i["output"] for i in second["input"] if i["type"] == "custom_tool_call_output")
    assert "target_language" in str(output)
    assert "Greeting in French" in str(output)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_decorated_handlers_are_async_functions_after_copy(asynchronous):
    def greet(name: str) -> str:
        return f"Hello, {name}!"

    async def greet_async(name: str) -> str:
        return greet(name)

    decorated = function_tool(greet_async if asynchronous else greet)
    values = asdict(decorated)
    restored = FunctionTool(**{f.name: values[f.name] for f in fields(decorated) if f.init})

    async def run():
        for copied in (decorated, restored, replace(decorated)):
            assert inspect.iscoroutinefunction(copied.handler)
            assert list(inspect.signature(copied.handler).parameters) == ["arguments"]
            assert await copied.handler({"name": "Jo"}) == "Hello, Jo!"

        async def replacement(_arguments):
            return "Replacement"

        changed = replace(decorated, handler=replacement)
        assert await changed._handler_for_call(lambda: None)({"name": "Jo"}) == "Replacement"

    asyncio.run(run())


def test_replacement_handler_keeps_its_own_invocation():
    calls = []

    @function_tool
    def original() -> str:
        calls.append("original")
        return "original"

    @wraps(original.handler)
    async def reject(_arguments):
        raise RuntimeError("rejected")

    async def run():
        changed = replace(original, handler=reject)
        with pytest.raises(RuntimeError, match="rejected"):
            await changed._handler_for_call(lambda: None)({})
        assert not calls

        custom = AsyncMock(return_value="custom")
        changed = replace(original, handler=custom)
        assert await changed._handler_for_call(lambda: None)({}) == "custom"
        custom.assert_awaited_once_with({})
        assert not calls

    asyncio.run(run())


@pytest.mark.parametrize("fail", [False, True])
def test_direct_sync_handler_preserves_cancellation_after_worker_finishes(fail):
    async def run():
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        @function_tool
        def callback() -> str:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(10)
            if fail:
                raise ValueError("Late tool failure")
            return "finished"

        assert callback.handler is not None
        task = asyncio.create_task(callback.handler({}))
        try:
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError) as error:
                await task
            assert task.cancelled()
            assert error.value.__context__ is None
            assert error.value.__cause__ is None
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 15))


def test_direct_sync_handler_keeps_uncancelled_failure():
    @function_tool
    def callback() -> str:
        raise ValueError("Tool failure")

    async def run():
        assert callback.handler is not None
        with pytest.raises(ValueError, match="Tool failure"):
            await callback.handler({})

    asyncio.run(run())
