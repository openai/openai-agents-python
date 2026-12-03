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

from openai_agents.codex import Agent, FunctionTool, ToolCallOutputItem, function_tool
from openai_agents.codex.tool import tool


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


def test_code_mode_can_discover_and_call_a_deferred_function(mock_model, greeting_agent):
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
