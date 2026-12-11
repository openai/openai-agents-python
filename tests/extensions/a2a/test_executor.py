"""Exercise real A2A scheduling and storage with deterministic Agents SDK runs."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest
from a2a.helpers.proto_helpers import (
    get_artifact_text,
    get_data_parts,
    new_data_message,
    new_text_message,
)
from a2a.server.agent_execution import RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    Role,
    SendMessageRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatusUpdateEvent,
)
from pydantic import BaseModel
from starlette.applications import Starlette

from agents import Agent, RunConfig, RunState, SQLiteSession
from agents.decorators import tool
from agents.extensions.a2a import A2AClient, A2AExecutor
from agents.testing import ScriptedModel, assistant_message, function_call

URL = "https://inventory.example/rpc"
CARD = AgentCard(
    name="Inventory",
    description="Check stock",
    version="1",
    capabilities=AgentCapabilities(streaming=True),
    supported_interfaces=[
        AgentInterface(url=URL, protocol_binding="JSONRPC", protocol_version="1.0")
    ],
)
CONFIG = RunConfig(tracing_disabled=True)


@asynccontextmanager
async def service(
    executor: A2AExecutor, store: InMemoryTaskStore | None = None
) -> AsyncIterator[tuple[A2AClient, DefaultRequestHandler]]:
    handler = DefaultRequestHandler(
        agent_executor=executor, task_store=store or InMemoryTaskStore(), agent_card=CARD
    )
    app = Starlette(routes=create_jsonrpc_routes(handler, "/rpc"))
    try:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)) as http:
            yield A2AClient(card=CARD, rpc_url=URL, http_client=http, timeout=5), handler
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_structured_round_trip() -> None:
    class Stock(BaseModel):
        count: int

    model = ScriptedModel([[assistant_message('{"count":7}')]])
    agent = Agent(name="Inventory", model=model, output_type=Stock)
    async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, _):
        task = await client.send_message(new_data_message({"product": "mug"}, role=Role.ROLE_USER))
        assert isinstance(task, Task) and task.status.state == TaskState.TASK_STATE_COMPLETED
        assert get_data_parts(task.artifacts[0].parts) == [{"count": 7}]
        assert model.last_call and model.last_call.input[0]["content"] == '{"product": "mug"}'


@pytest.mark.asyncio
async def test_progress_and_final_artifact_only() -> None:
    model = ScriptedModel([[assistant_message("ready")]])
    async with service(A2AExecutor(Agent(name="worker", model=model), run_config=CONFIG)) as (
        _,
        handler,
    ):
        events = [
            event
            async for event in handler.on_message_send_stream(
                SendMessageRequest(message=new_text_message("work", role=Role.ROLE_USER)),
                ServerCallContext(),
            )
        ]
        assert events[0].status.state == TaskState.TASK_STATE_SUBMITTED
        assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
        assert any(
            event.status.state == TaskState.TASK_STATE_WORKING
            for event in events
            if isinstance(event, TaskStatusUpdateEvent)
        )
        assert [
            get_artifact_text(e.artifact) for e in events if isinstance(e, TaskArtifactUpdateEvent)
        ] == ["ready"]


@pytest.mark.asyncio
async def test_cancel_one_job_leaves_another_running() -> None:
    # Independent events control completion without relying on request scheduling.
    entered = asyncio.Event()
    stopped = asyncio.Event()

    @tool(failure_error_function=None)
    async def block() -> str:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return "unused"

    model = ScriptedModel(
        [[function_call("block", {}, call_id="one")], [assistant_message("two finished")]]
    )
    agent = Agent(name="worker", model=model, tools=[block])
    async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, _):
        first = await client.send_message("one", return_immediately=True)
        assert isinstance(first, Task)
        await asyncio.wait_for(entered.wait(), 3)
        assert (await client.get_task(first.id)).status.state == TaskState.TASK_STATE_WORKING
        second = await client.send_message("two")
        assert isinstance(second, Task)
        canceled = await client.cancel_task(first.id, context_id=first.context_id)
        await asyncio.wait_for(stopped.wait(), 3)
        assert canceled.status.state == TaskState.TASK_STATE_CANCELED
        assert not (await client.get_task(first.id)).artifacts
        assert get_artifact_text((await client.get_task(second.id)).artifacts[0]) == "two finished"


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [True, False])
async def test_approval_after_worker_replacement(approve: bool) -> None:
    effects = []
    # Hold the approved tool until the remote caller has observed the resumed task.
    entered = asyncio.Event()
    release = asyncio.Event()

    @tool(needs_approval=True)
    async def purchase() -> str:
        entered.set()
        await release.wait()
        effects.append("purchased")
        return "ok"

    agent = Agent(
        name="worker",
        model=ScriptedModel(
            [[function_call("purchase", {}, call_id="purchase-1")], [assistant_message("done")]]
        ),
        tools=[purchase],
    )
    store = InMemoryTaskStore()
    saved: dict[str, str] = {}
    authorized = False

    class Decisions:
        async def save(self, request: RequestContext, state: RunState[Any, Any]) -> None:
            assert request.task_id
            saved[request.task_id] = state.to_string()

        async def resume(self, request: RequestContext) -> RunState[Any, Any] | None:
            if not authorized:
                return None
            assert request.task_id
            state = await RunState.from_string(agent, saved.pop(request.task_id))
            (pending,) = state.get_interruptions()
            if approve:
                state.approve(pending)
            else:
                state.reject(pending)
            return state

    async with service(A2AExecutor(agent, run_config=CONFIG, approvals=Decisions()), store) as (
        client,
        _,
    ):
        first = await client.send_message("buy")
        assert isinstance(first, Task) and first.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        assert first.id in saved and not effects
        assert "purchase-1" not in str(first)

    async with service(A2AExecutor(agent, run_config=CONFIG, approvals=Decisions()), store) as (
        client,
        _,
    ):
        paused = await client.send_message("approved", task_id=first.id)
        assert (
            isinstance(paused, Task) and paused.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        )
        assert first.id in saved and not effects
        authorized = True
        if approve:
            try:
                active = await client.send_message(
                    "check again",
                    task_id=first.id,
                    context_id=first.context_id,
                    return_immediately=True,
                )
                assert (
                    isinstance(active, Task) and active.status.state == TaskState.TASK_STATE_WORKING
                )
                await asyncio.wait_for(entered.wait(), 3)
                assert (
                    await client.get_task(first.id)
                ).status.state == TaskState.TASK_STATE_WORKING
            finally:
                release.set()

            async def finished() -> Task:
                while (
                    task := await client.get_task(first.id)
                ).status.state == TaskState.TASK_STATE_WORKING:
                    await asyncio.sleep(0)
                return task

            done = await asyncio.wait_for(finished(), 3)
        else:
            done = await client.send_message(
                "check again", task_id=first.id, context_id=first.context_id
            )
        assert isinstance(done, Task) and done.status.state == TaskState.TASK_STATE_COMPLETED
        assert not saved and effects == (["purchased"] if approve else [])


@pytest.mark.asyncio
async def test_followup_shares_session_but_starts_a_new_task() -> None:
    class Sessions(dict[str, SQLiteSession]):
        async def __call__(self, request: RequestContext) -> SQLiteSession:
            assert request.context_id
            if request.context_id not in self:
                self[request.context_id] = SQLiteSession(request.context_id)
            return self[request.context_id]

    sessions = Sessions()
    model = ScriptedModel([[assistant_message("seven")], [assistant_message("five")]])
    agent = Agent(name="inventory", model=model)
    try:
        async with service(A2AExecutor(agent, run_config=CONFIG, session_factory=sessions)) as (
            client,
            _,
        ):
            first = await client.send_message("blue mugs")
            assert isinstance(first, Task)
            second = await client.send_message("and green?", context_id=first.context_id)
            assert isinstance(second, Task)
            assert second.id != first.id and second.context_id == first.context_id
            assert model.last_call and len(model.last_call.input) == 3
            assert model.last_call.input[0]["content"] == "blue mugs"
            assert model.last_call.input[-1]["content"] == "and green?"
    finally:
        for item in sessions.values():
            item.close()


@pytest.mark.asyncio
async def test_custom_mappers_and_context_factory() -> None:
    from a2a.types import Part

    from agents import RunContextWrapper

    @tool
    async def owner(ctx: RunContextWrapper[str]) -> str:
        return ctx.context

    async def context(request: RequestContext) -> str:
        return "assigned owner"

    model = ScriptedModel([[function_call("owner", {}, call_id="lookup")]])
    agent = Agent(name="worker", model=model, tools=[owner], tool_use_behavior="stop_on_first_tool")
    executor = A2AExecutor(
        agent,
        run_config={"tracing_disabled": True},
        context_factory=context,
        input_mapper=lambda message: message.parts[0].text.upper(),
        output_mapper=lambda result: [Part(text=f"Visible to {result}")],
    )
    async with service(executor) as (client, _):
        task = await client.send_message("who?")
        assert isinstance(task, Task)
        assert get_artifact_text(task.artifacts[0]) == "Visible to assigned owner"
        assert model.last_call and model.last_call.input[0]["content"] == "WHO?"


@pytest.mark.asyncio
async def test_failed_run_does_not_publish_exception() -> None:
    agent = Agent(name="worker", model=ScriptedModel([RuntimeError("private details")]))
    async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, _):
        task = await client.send_message("go")
        assert isinstance(task, Task) and task.status.state == TaskState.TASK_STATE_FAILED
        assert not task.artifacts and "private details" not in str(task)


@pytest.mark.asyncio
async def test_unconfigured_approval_does_not_run_tool() -> None:
    called = False

    @tool(needs_approval=True)
    async def submit() -> str:
        nonlocal called
        called = True
        return "ok"

    model = ScriptedModel([[function_call("submit", {}, call_id="order")]])
    agent = Agent(name="worker", model=model, tools=[submit])
    async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, _):
        task = await client.send_message("go")
        assert isinstance(task, Task) and task.status.state == TaskState.TASK_STATE_FAILED
        assert not called and not task.artifacts


@pytest.mark.asyncio
async def test_unsupported_input_fails_before_model_call() -> None:
    from a2a.types import Message, Part

    from agents.extensions.a2a import A2AError

    model = ScriptedModel([[assistant_message("unexpected")]])
    agent = Agent(name="worker", model=model)
    async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, _):
        with pytest.raises(A2AError):
            await client.send_message(
                Message(message_id="id", role=Role.ROLE_USER, parts=[Part(raw=b"binary")])
            )
        assert model.last_call is None


@pytest.mark.asyncio
async def test_lossy_json_output_fails_without_artifact() -> None:
    class Receipt(BaseModel):
        number: int

    model = ScriptedModel([[assistant_message('{"number":9007199254740993}')]])
    agent = Agent(name="worker", model=model, output_type=Receipt)
    async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, _):
        task = await client.send_message("receipt")
        assert isinstance(task, Task) and task.status.state == TaskState.TASK_STATE_FAILED
        assert not task.artifacts


@pytest.mark.asyncio
async def test_tool_local_cancellation_settles_as_failed() -> None:
    @tool(failure_error_function=None)
    async def reserve() -> str:
        # Only the tool's child job is canceled. The A2A request is still active.
        job = asyncio.create_task(asyncio.sleep(0, result="reserved"))
        job.cancel()
        return await job

    model = ScriptedModel([[function_call("reserve", {}, call_id="reservation")]])
    agent = Agent(name="worker", model=model, tools=[reserve])
    async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, _):
        task = await client.send_message("reserve")
        assert isinstance(task, Task) and task.status.state == TaskState.TASK_STATE_FAILED
        stored = await client.get_task(task.id)
        assert stored.status.state == TaskState.TASK_STATE_FAILED
        assert not stored.artifacts
