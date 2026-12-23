"""Verify that a scoped stop prevents new work when an SDK extension resumes."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, ParamSpec, TypeVar, cast

import pytest
from openai.types.responses.response_prompt_param import ResponsePromptParam

from agents import (
    Agent,
    GuardrailFunctionOutput,
    ModelProvider,
    OpenAIChatCompletionsModel,
    OutputGuardrail,
    RunConfig,
    RunContextWrapper,
    Runner,
    Tool,
    ToolsToFinalOutputResult,
    handoff,
)
from agents.decorators import tool
from agents.prompts import GenerateDynamicPromptData, Prompt
from agents.run_internal.run_cancellation import _run_with_cancellation
from agents.sandbox.capabilities import Shell, ShellToolSet
from agents.sandbox.types import ExecResult
from agents.testing import (
    SandboxCall,
    ScriptedModel,
    assistant_message,
    function_call,
    scripted_sandbox_session,
)
from agents.tool_guardrails import (
    ToolGuardrailFunctionOutput,
    ToolOutputGuardrail,
    ToolOutputGuardrailData,
)
from tests.utils.run_cancellation import assert_still_waiting, cancel_and_release, start_in_handoff


@pytest.mark.asyncio
async def test_stop_after_accepted_turn_skips_model_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready, release = asyncio.Event(), asyncio.Event()
    late: list[str | None] = []

    @tool
    async def work() -> str:
        return "ok"

    scripted = ScriptedModel(
        [[function_call("work", {}, call_id=call_id)] for call_id in ("first", "second")]
    )
    # Chat Completions accepts this conversation setting with output guardrails.
    # Script just inference so we can observe provisioning between turns.
    chat = OpenAIChatCompletionsModel("test", openai_client=cast(Any, object()))
    monkeypatch.setattr(chat, "get_response", scripted.get_response)

    class Provider(ModelProvider):
        def get_model(self, model_name: str | None) -> OpenAIChatCompletionsModel:
            if ready.is_set():
                late.append(model_name)
            return chat

    async def decide(context: Any, results: Any) -> ToolsToFinalOutputResult:
        if len(scripted.calls) == 2:
            ready.set()
            await release.wait()
        return ToolsToFinalOutputResult(is_final_output=False)

    def allow(*args: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    agent = Agent(
        name="worker",
        tools=[work],
        tool_use_behavior=decide,
        output_guardrails=[OutputGuardrail(guardrail_function=allow)],
    )
    config = RunConfig(model_provider=Provider())
    task = start_in_handoff(
        agent, lambda: Runner.run(agent, "go", previous_response_id="previous", run_config=config)
    )
    await cancel_and_release(task, ready, release)
    assert not late


@pytest.mark.asyncio
async def test_stopped_approval_resume_skips_discovery_and_can_retry() -> None:
    events: list[str] = []
    stopping = False

    def enabled(*args: Any) -> bool:
        if stopping:
            # Finish the handoff check and select the stop before discovery resumes.
            loop = asyncio.get_running_loop()
            loop.call_soon(loop.call_soon, task.cancel)
        return True

    @tool(needs_approval=True)
    async def write() -> str:
        events.append("write")
        return "ok"

    class AgentWithCatalog(Agent[Any]):
        async def get_all_tools(self, run_context: RunContextWrapper[Any]) -> list[Tool]:
            events.append("discover")
            return [write]

    model = ScriptedModel([[function_call("write", {}, call_id="w")], [assistant_message("ok")]])
    target = Agent(name="target", model=model)
    agent = AgentWithCatalog(
        name="root", model=model, handoffs=[handoff(target, is_enabled=enabled)]
    )
    state = (await Runner.run(agent, "go")).to_state()
    state.approve(state.get_interruptions()[0])

    stopping = True
    events.clear()
    task = start_in_handoff(target, lambda: Runner.run(agent, state))
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert not events

    stopping = False
    result = await _run_with_cancellation(lambda: Runner.run(agent, state))
    assert result.final_output == "ok"
    assert events.count("write") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["catalog", "instructions", "prompt"])
async def test_preparing_agent_checks_stop_before_using_application_callback(stage: str) -> None:
    ready, release = asyncio.Event(), asyncio.Event()
    calls: list[str] = []

    async def prepare(operation: str) -> None:
        if operation == stage:
            ready.set()
            await release.wait()

    class Worker(Agent[None]):
        async def get_all_tools(self, run_context: RunContextWrapper[None]) -> list[Tool]:
            await prepare("catalog")
            return await super().get_all_tools(run_context)

        async def get_mcp_tools(self, run_context: RunContextWrapper[None]) -> list[Tool]:
            calls.append("catalog")
            return []

        async def get_system_prompt(self, run_context: RunContextWrapper[None]) -> str | None:
            await prepare("instructions")
            return await super().get_system_prompt(run_context)

        async def get_prompt(
            self, run_context: RunContextWrapper[None]
        ) -> ResponsePromptParam | None:
            await prepare("prompt")
            return await super().get_prompt(run_context)

    def instructions(context: RunContextWrapper[None], agent: Agent[None]) -> str:
        calls.append("instructions")
        return "Be brief."

    def prompt(data: GenerateDynamicPromptData) -> Prompt:
        calls.append("prompt")
        return {"id": "greeting"}

    model = ScriptedModel([[assistant_message("ok")]])
    worker = Worker(name="worker", instructions=instructions, prompt=prompt, model=model)
    task = start_in_handoff(worker, lambda: Runner.run(worker, "stop"))
    await cancel_and_release(task, ready, release)
    assert stage not in calls and not model.calls
    result = await _run_with_cancellation(lambda: Runner.run(worker, "go"))
    assert result.final_output == "ok" and stage in calls


_P = ParamSpec("_P")
_T = TypeVar("_T")


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["permission", "catalog"])
async def test_return_connection_after_stopped_discovery(query: str) -> None:
    checking, reply, closing, release = (asyncio.Event() for _ in range(4))
    permissions = Agent(name="permissions")
    events: list[str] = []

    async def granted(context: RunContextWrapper[None], agent: object) -> bool:
        checking.set()
        await reply.wait()
        return bool(await permissions.get_all_tools(context))

    @tool(is_enabled=granted)
    async def export() -> str:
        return "exported"

    catalog = Agent(name="catalog", tools=[export])

    @tool(timeout=123)
    async def describe(context: RunContextWrapper[None]) -> str:
        try:
            if query == "catalog":
                return str(len(await catalog.get_all_tools(context)))
            return str(await granted(context, catalog))
        finally:
            closing.set()
            await release.wait()
            events.append("connection returned")

    call = function_call("describe", {}, call_id="describe")
    worker = Agent(name="worker", model=ScriptedModel([[call]]), tools=[describe])
    task = start_in_handoff(worker, lambda: Runner.run(worker, "go"))
    try:
        await asyncio.wait_for(checking.wait(), 3)
        task.cancel()
        reply.set()
        await asyncio.wait_for(closing.wait(), 3)
        await assert_still_waiting(task)
    finally:
        reply.set()
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    assert task.cancelled() and events == ["connection returned"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["approval", "tool", "metadata", "guardrail", "shell", "handoff"])
async def test_stop_while_waiting_for_capacity(stage: str) -> None:
    import inspect

    from agents.mcp.util import MCPUtil
    from tests.mcp.helpers import FakeMCPServer

    waiting, capacity = asyncio.Event(), asyncio.Event()
    calls: list[str] = []

    async def reserve(operation: str) -> None:
        if operation == stage:
            waiting.set()
            await capacity.wait()

    def limit(operation: str, fn: Callable[_P, Awaitable[_T]]) -> Callable[_P, Awaitable[_T]]:
        async def invoke(*args: _P.args, **kwargs: _P.kwargs) -> _T:
            await reserve(operation)
            return await fn(*args, **kwargs)

        return invoke

    def exec_command(call: SandboxCall) -> ExecResult:
        calls.append("shell")
        return ExecResult(stdout=b"done", stderr=b"", exit_code=0)

    def configure(tools: ShellToolSet) -> None:
        tools.exec_command.on_invoke_tool = limit("shell", tools.exec_command.on_invoke_tool)

    shell = Shell(configure_tools=configure)
    shell.bind(scripted_sandbox_session([{"method": "exec", "responder": exec_command}] * 2))

    class MeteredCheck(ToolOutputGuardrail[None]):
        async def run(self, data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
            await reserve("guardrail")
            return await super().run(data)

    def check(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        calls.append("guardrail")
        return ToolGuardrailFunctionOutput.allow()

    def metadata(context: Any) -> dict[str, Any]:
        calls.append("metadata")
        return {}

    def approval(*args: Any) -> bool:
        calls.append("approval")
        return False

    worker: Agent[None] = Agent(name="sender")
    server = FakeMCPServer(require_approval=approval, tool_meta_resolver=metadata)
    server.add_tool("send", {"type": "object", "properties": {}})
    (send,) = await server.list_tools()
    policy = MCPUtil.to_function_tool(send, server, False, agent=worker).needs_approval
    assert inspect.iscoroutinefunction(policy)
    deliver = limit("metadata", MCPUtil.invoke_mcp_tool)

    @tool(
        needs_approval=limit("approval", policy),
        tool_output_guardrails=[MeteredCheck(guardrail_function=check)],
    )
    async def publish(context: RunContextWrapper[None]) -> str:
        calls.append("tool")
        await deliver(server, send, context, "{}")
        return "sent"

    def notify(context: RunContextWrapper[None]) -> None:
        calls.append("handoff")

    recipient = Agent(name="recipient", model=ScriptedModel([[assistant_message("ok")]]))
    transfer = handoff(recipient, on_handoff=notify)
    publish.on_invoke_tool = limit("tool", publish.on_invoke_tool)
    transfer.on_invoke_handoff = limit("handoff", transfer.on_invoke_handoff)

    def plan() -> ScriptedModel:
        return ScriptedModel(
            [
                [function_call("publish", {}, call_id="publish")],
                [function_call("exec_command", {"cmd": "publish"}, call_id="shell")],
                [function_call(transfer.tool_name, {}, call_id="notify")],
            ]
        )

    worker.model = plan()
    worker.handoffs = [transfer]
    worker.tools = [publish, *shell.tools()]
    task = start_in_handoff(worker, lambda: Runner.run(worker, "stop"))
    await cancel_and_release(task, waiting, capacity)
    expected = ["approval", "tool", "metadata", "guardrail", "shell", "handoff"]
    assert calls == expected[: expected.index(stage)]
    calls.clear()
    worker.model = plan()
    result = await _run_with_cancellation(lambda: Runner.run(worker, "go"))
    assert result.final_output == "ok" and calls == expected
