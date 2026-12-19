"""Exercise real A2A scheduling and storage with deterministic Agents SDK runs."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, cast

import httpx2
import pytest
from a2a.client import ClientCallContext
from a2a.client.transports import JsonRpcTransport
from a2a.helpers.proto_helpers import (
    get_artifact_text,
    get_data_parts,
    new_data_message,
    new_text_artifact,
    new_text_message,
)
from a2a.plugins import ExecutionPlugin, PluginManager, SequentialPluginManager
from a2a.server.agent_execution import RequestContext
from a2a.server.agent_execution.plugin_agent_executor import PluginAgentExecutor
from a2a.server.context import ServerCallContext
from a2a.server.events import Event, EventQueue
from a2a.server.request_handlers import DefaultRequestHandler, LegacyRequestHandler
from a2a.server.routes import create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Artifact,
    CancelTaskRequest,
    GetTaskRequest,
    Message,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatusUpdateEvent,
)
from a2a.utils.errors import InvalidParamsError
from pydantic import BaseModel
from starlette.applications import Starlette

from agents import (
    Agent,
    AgentHooks,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    RunResult,
    RunState,
    SQLiteSession,
    TResponseInputItem,
)
from agents.decorators import tool
from agents.extensions.a2a import (
    A2AExecutor,
    A2APublisher,
    A2ARetryableResumeError,
    A2ARunOptions,
    with_publisher,
)
from agents.testing import ScriptedModel, assistant_message, function_call

URL = "https://inventory.example/rpc"
CARD = AgentCard(
    name="Inventory",
    description="Check stock",
    version="1",
    default_input_modes=["text/plain", "application/json"],
    default_output_modes=["text/plain", "application/json"],
    skills=[AgentSkill(id="stock", name="Stock", description="Check stock.", tags=["shop"])],
    capabilities=AgentCapabilities(streaming=True),
    supported_interfaces=[
        AgentInterface(url=URL, protocol_binding="JSONRPC", protocol_version="1.0")
    ],
)
CONFIG = RunConfig(tracing_disabled=True)


@asynccontextmanager
async def service(
    executor: A2AExecutor,
    store: InMemoryTaskStore | None = None,
    *,
    plugins: PluginManager | None = None,
) -> AsyncIterator[tuple[JsonRpcTransport, DefaultRequestHandler]]:
    handler = DefaultRequestHandler(
        agent_executor=executor,
        task_store=store or InMemoryTaskStore(),
        agent_card=CARD,
        plugins=plugins,
    )
    app = Starlette(routes=create_jsonrpc_routes(handler, "/rpc"))
    try:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)) as http:
            yield JsonRpcTransport(http, CARD, URL, is_shared_httpx=True), handler
    finally:
        await handler.aclose()


def rpc_context() -> ClientCallContext:
    return ClientCallContext(service_parameters={"A2A-Version": "1.0"})


async def send(
    client: JsonRpcTransport,
    message: str | Message,
    *,
    context_id: str | None = None,
    task_id: str | None = None,
    return_immediately: bool = False,
    accepted_output_modes: list[str] | None = None,
) -> Task:
    if isinstance(message, str):
        message = new_text_message(
            message, role=Role.ROLE_USER, context_id=context_id, task_id=task_id
        )
    response = await client.send_message(
        SendMessageRequest(
            message=message,
            configuration=SendMessageConfiguration(
                return_immediately=return_immediately, accepted_output_modes=accepted_output_modes
            ),
        ),
        context=rpc_context(),
    )
    assert response.HasField("task")
    return response.task


@pytest.mark.asyncio
async def test_structured_round_trip() -> None:
    class Stock(BaseModel):
        count: int

    model = ScriptedModel([[assistant_message('{"count":7}')]])
    agent = Agent(name="Inventory", model=model, output_type=Stock)
    async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, _):
        task = await send(client, new_data_message({"product": "mug"}, role=Role.ROLE_USER))
        assert task.status.state == TaskState.TASK_STATE_COMPLETED
        assert get_data_parts(task.artifacts[0].parts) == [{"count": 7}]
        assert model.last_call and model.last_call.input[0]["content"] == '{"product": "mug"}'


@pytest.mark.asyncio
async def test_nested_models_and_dataclasses_as_data_parts() -> None:
    class Line(BaseModel):
        count: int

    @dataclass
    class Receipt:
        count: int

    for output_type, response, expected in (
        (list[Line], '{"response":[{"count":7}]}', [{"count": 7}]),
        (Receipt, '{"response":{"count":7}}', {"count": 7}),
    ):
        model = ScriptedModel([[assistant_message(response)]])
        agent = Agent(name="inventory", model=model, output_type=output_type)
        async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, _):
            task = await send(client, "stock")
            assert task.status.state == TaskState.TASK_STATE_COMPLETED
            assert get_data_parts(task.artifacts[0].parts) == [expected]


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
    async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, handler):
        stream = handler.on_message_send_stream(
            SendMessageRequest(message=new_text_message("one", role=Role.ROLE_USER)),
            ServerCallContext(),
        )
        first = await anext(stream)
        assert isinstance(first, Task)
        await asyncio.wait_for(entered.wait(), 3)
        assert (
            await client.get_task(GetTaskRequest(id=first.id), context=rpc_context())
        ).status.state == TaskState.TASK_STATE_WORKING
        second = await send(client, "two")
        canceled = await client.cancel_task(CancelTaskRequest(id=first.id), context=rpc_context())
        await asyncio.wait_for(stopped.wait(), 3)
        assert canceled.status.state == TaskState.TASK_STATE_CANCELED
        statuses = [
            event.status.state async for event in stream if isinstance(event, TaskStatusUpdateEvent)
        ]
        assert statuses[-1] == TaskState.TASK_STATE_CANCELED
        stored = await client.get_task(GetTaskRequest(id=first.id), context=rpc_context())
        assert stored.status.state == statuses[-1] and not stored.artifacts
        other = await client.get_task(GetTaskRequest(id=second.id), context=rpc_context())
        assert get_artifact_text(other.artifacts[0]) == "two finished"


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

        async def claim(self, request: RequestContext) -> RunState[Any, Any] | None:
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
        first = await send(client, "buy")
        assert first.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        assert first.id in saved and not effects
        assert "purchase-1" not in str(first)

    async with service(A2AExecutor(agent, run_config=CONFIG, approvals=Decisions()), store) as (
        client,
        _,
    ):
        paused = await send(client, "approved", task_id=first.id)
        assert paused.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        assert first.id in saved and not effects
        authorized = True
        # The official helper defaults to ROLE_AGENT. A corrected retry must still work.
        wrong_role = new_text_message("rejected follow-up", task_id=first.id)
        wrong_role.metadata.update({"label": "rejected metadata"})
        waiting_for_user = await send(client, wrong_role)
        assert waiting_for_user.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        stored = await client.get_task(GetTaskRequest(id=first.id), context=rpc_context())
        assert "rejected follow-up" not in str(stored.history)
        assert "rejected metadata" not in str(stored.history)
        assert stored.history[-1].role == Role.ROLE_USER
        assert first.id in saved and not entered.is_set()

        async def unavailable(request: RequestContext) -> A2ARunOptions[Any]:
            raise A2ARetryableResumeError("private database details")

        offline = A2AExecutor(agent, run_config=CONFIG, approvals=Decisions(), prepare=unavailable)
        async with service(offline, store) as (retry_client, _):
            waiting = await send(retry_client, "retry", task_id=first.id)
            assert waiting.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
            assert "private database details" not in str(waiting)
            assert first.id in saved and not entered.is_set()
        if approve:
            try:
                active = await send(
                    client,
                    "check again",
                    task_id=first.id,
                    context_id=first.context_id,
                    return_immediately=True,
                )
                assert active.status.state == TaskState.TASK_STATE_WORKING
                await asyncio.wait_for(entered.wait(), 3)
                assert (
                    await client.get_task(GetTaskRequest(id=first.id), context=rpc_context())
                ).status.state == TaskState.TASK_STATE_WORKING
            finally:
                release.set()

            async def finished() -> Task:
                while (
                    task := await client.get_task(
                        GetTaskRequest(id=first.id), context=rpc_context()
                    )
                ).status.state == TaskState.TASK_STATE_WORKING:
                    await asyncio.sleep(0)
                return task

            done = await asyncio.wait_for(finished(), 3)
        else:
            done = await send(client, "check again", task_id=first.id, context_id=first.context_id)
        assert done.status.state == TaskState.TASK_STATE_COMPLETED
        assert not saved and effects == (["purchased"] if approve else [])


@pytest.mark.asyncio
async def test_followup_shares_session_but_starts_a_new_task() -> None:
    class Sessions(dict[str, SQLiteSession]):
        async def __call__(self, request: RequestContext) -> A2ARunOptions[Any]:
            assert request.context_id
            if request.context_id not in self:
                self[request.context_id] = SQLiteSession(request.context_id)
            return {"session": self[request.context_id]}

    sessions = Sessions()
    model = ScriptedModel([[assistant_message("seven")], [assistant_message("five")]])
    agent = Agent(name="inventory", model=model)

    try:
        async with service(A2AExecutor(agent, run_config=CONFIG, prepare=sessions)) as (
            client,
            _,
        ):
            first = await send(client, "blue mugs")
            second = await send(client, "and green?", context_id=first.context_id)
            assert second.id != first.id and second.context_id == first.context_id
            assert model.last_call and len(model.last_call.input) == 3
            assert model.last_call.input[0]["content"] == "blue mugs"
            assert model.last_call.input[-1]["content"] == "and green?"
    finally:
        for item in sessions.values():
            item.close()


@pytest.mark.asyncio
async def test_custom_mappers_and_preparation() -> None:

    @tool
    async def owner(ctx: RunContextWrapper[str]) -> str:
        return ctx.context

    async def context(request: RequestContext) -> A2ARunOptions[str]:
        return {"context": "assigned owner"}

    model = ScriptedModel([[function_call("owner", {}, call_id="lookup")]])
    agent = Agent(name="worker", model=model, tools=[owner], tool_use_behavior="stop_on_first_tool")

    async def output(result: RunResult, request: RequestContext) -> list[Artifact]:
        assert request.configuration
        (mode,) = request.configuration.accepted_output_modes
        return [
            new_text_artifact("Owner", text=f"Visible to {result.final_output}", media_type=mode)
        ]

    executor = A2AExecutor(
        agent,
        run_config=CONFIG,
        prepare=context,
        input_mapper=lambda message: message.parts[0].text.upper(),
        output_mapper=output,
    )
    async with service(executor) as (client, _):
        task = await send(client, "who?", accepted_output_modes=["text/markdown"])
        assert get_artifact_text(task.artifacts[0]) == "Visible to assigned owner"
        assert task.artifacts[0].parts[0].media_type == "text/markdown"
        assert model.last_call and model.last_call.input[0]["content"] == "WHO?"


@pytest.mark.asyncio
async def test_failed_run_does_not_publish_exception() -> None:
    agent = Agent(name="worker", model=ScriptedModel([RuntimeError("private details")]))
    async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, _):
        task = await send(client, "go")
        assert task.status.state == TaskState.TASK_STATE_FAILED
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
        task = await send(client, "go")
        assert task.status.state == TaskState.TASK_STATE_FAILED
        assert not called and not task.artifacts


@pytest.mark.asyncio
async def test_unsupported_input_fails_before_model_call() -> None:
    from a2a.types import Part

    model = ScriptedModel([[assistant_message("unexpected")]])
    agent = Agent(name="worker", model=model)
    async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, _):
        for part in (Part(raw=b"binary"), Part(text="")):
            with pytest.raises(InvalidParamsError):
                await send(client, Message(message_id="id", role=Role.ROLE_USER, parts=[part]))
        assert model.last_call is None


@pytest.mark.asyncio
async def test_wrong_role_on_first_message_keeps_rejected_content_out_of_history() -> None:
    from a2a.types import ListTasksRequest

    store = InMemoryTaskStore()
    model = ScriptedModel([])
    executor = A2AExecutor(Agent(name="worker", model=model), run_config=CONFIG)
    async with service(executor, store) as (client, _):
        message = new_text_message("rejected text")
        message.metadata.update({"detail": "rejected metadata"})
        with pytest.raises(InvalidParamsError):
            await send(client, message)
        assert model.last_call is None
        tasks = await store.list(ListTasksRequest(history_length=10), ServerCallContext())
        assert len(tasks.tasks) == 1
        task = tasks.tasks[0]
        assert task.status.state == TaskState.TASK_STATE_FAILED
        assert "rejected" not in str(task.history)
        assert all(item.role == Role.ROLE_USER for item in task.history)


@pytest.mark.asyncio
async def test_unexpected_mapper_failure_does_not_chain_private_error() -> None:
    from a2a.utils.errors import InternalError

    def lookup(message: Message) -> str:
        raise RuntimeError("private lookup details")

    executor = A2AExecutor(Agent(name="worker", model=ScriptedModel([])), input_mapper=lookup)
    async with service(executor) as (_, handler):
        with pytest.raises(InternalError) as caught:
            await handler.on_message_send(
                SendMessageRequest(message=new_text_message("go", role=Role.ROLE_USER)),
                ServerCallContext(),
            )
        assert caught.value.__context__ is None and caught.value.__cause__ is None
        assert "private" not in str(caught.value)


@pytest.mark.asyncio
async def test_lossy_json_output_fails_without_artifact() -> None:
    class Receipt(BaseModel):
        number: int

    model = ScriptedModel([[assistant_message('{"number":9007199254740993}')]])
    agent = Agent(name="worker", model=model, output_type=Receipt)
    async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, _):
        task = await send(client, "receipt")
        assert task.status.state == TaskState.TASK_STATE_FAILED
        assert not task.artifacts


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_request", [False, True])
async def test_canceled_mapper_lookup_settles_task(cancel_request: bool) -> None:
    entered = asyncio.Event()
    lookup = asyncio.create_task(asyncio.Event().wait())

    async def output(result: RunResult, request: RequestContext) -> list[Artifact]:
        entered.set()
        await lookup
        raise AssertionError("Expected cancellation")

    agent = Agent(name="worker", model=ScriptedModel([[assistant_message("done")]]))
    async with service(A2AExecutor(agent, run_config=CONFIG, output_mapper=output)) as (
        client,
        handler,
    ):
        stream = handler.on_message_send_stream(
            SendMessageRequest(message=new_text_message("go", role=Role.ROLE_USER)),
            ServerCallContext(),
        )
        try:
            first = await anext(stream)
            assert isinstance(first, Task)
            await asyncio.wait_for(entered.wait(), 3)
            if cancel_request:
                await client.cancel_task(CancelTaskRequest(id=first.id), context=rpc_context())
            else:
                lookup.cancel()
            states = [e.status.state async for e in stream if isinstance(e, TaskStatusUpdateEvent)]
            stored = await client.get_task(GetTaskRequest(id=first.id), context=rpc_context())
            expected = (
                TaskState.TASK_STATE_CANCELED if cancel_request else TaskState.TASK_STATE_FAILED
            )
            assert stored.status.state == expected
            assert states[-1] == expected and not stored.artifacts
            assert lookup.cancelled()
        finally:
            lookup.cancel()
            await asyncio.gather(lookup, return_exceptions=True)


def approval_executor(
    calls: list[str], *, followup: A2ARunOptions[Any] | None = None
) -> A2AExecutor:
    @tool(needs_approval=True)
    async def reserve() -> str:
        calls.append("reserve")
        return "reserved"

    class Decisions:
        async def save(self, request: RequestContext, state: RunState[Any, Any]) -> None:
            self.state = state

        async def claim(self, request: RequestContext) -> RunState[Any, Any]:
            calls.append("claim")
            (pending,) = self.state.get_interruptions()
            self.state.approve(pending)
            return self.state

    def prepare(request: RequestContext) -> A2ARunOptions[Any]:
        calls.append("prepare")
        if request.current_task is not None and followup is not None:
            return followup
        return {}

    agent = Agent(
        name="worker",
        model=ScriptedModel([[function_call("reserve", {}, call_id="reserve-1")]]),
        tools=[reserve],
        tool_use_behavior="stop_on_first_tool",
    )
    return A2AExecutor(agent, run_config=CONFIG, prepare=prepare, approvals=Decisions())


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True], ids=["direct", "execution-plugin"])
async def test_legacy_handler_omits_rejected_followup_from_task_history(wrapped: bool) -> None:
    class NormalizeRequest(ExecutionPlugin):
        async def before_execution(self, request_context: RequestContext) -> None:
            # The handler resolved the IDs and staged a copy before the plugin ran.
            current = request_context.current_task
            message = request_context.message
            if current is not None and message is not None and message.role == Role.ROLE_AGENT:
                message.ClearField("task_id")
                message.ClearField("context_id")
                current.history.append(new_text_message("audit note"))

    calls: list[str] = []
    executor = approval_executor(calls)
    handler = LegacyRequestHandler(
        agent_executor=PluginAgentExecutor(executor, SequentialPluginManager(NormalizeRequest()))
        if wrapped
        else executor,
        task_store=InMemoryTaskStore(),
        agent_card=CARD,
    )
    app = Starlette(routes=create_jsonrpc_routes(handler, "/rpc"))
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)) as http:
        client = JsonRpcTransport(http, CARD, URL, is_shared_httpx=True)
        paused = await send(client, "reserve")
        assert paused.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

        # Reuse the genuine agent's ID and let the handler infer the context ID.
        rejected = new_text_message("rejected follow-up", role=Role.ROLE_AGENT, task_id=paused.id)
        rejected.message_id = paused.status.message.message_id
        rejected.metadata.update({"detail": "rejected metadata"})
        response = await client.send_message(
            SendMessageRequest(message=rejected), context=rpc_context()
        )
        stored = await client.get_task(GetTaskRequest(id=paused.id), context=rpc_context())
        assert stored == paused
        assert response.HasField("message")
        assert response.message.role == Role.ROLE_AGENT
        assert response.message.task_id == paused.id
        assert response.message.context_id == paused.context_id
        assert "user message" in response.message.parts[0].text
        assert "rejected" not in str(response.message)
        assert calls == ["prepare"]

        done = await send(client, "check again", task_id=paused.id)
        assert done.status.state == TaskState.TASK_STATE_COMPLETED
        assert calls == ["prepare", "prepare", "claim", "reserve"]


@pytest.mark.asyncio
async def test_replaying_an_agent_message_preserves_the_original_history() -> None:
    async with service(approval_executor([])) as (client, _):
        paused = await send(client, "reserve")
        # A duplicate user message leaves the agent's previous status at the end of history.
        waiting = await send(client, paused.history[0], accepted_output_modes=["image/png"])
        assert waiting.history[-1] == paused.status.message
        await send(client, waiting.history[-1])
        stored = await client.get_task(GetTaskRequest(id=paused.id), context=rpc_context())
        assert list(stored.history[: len(waiting.history)]) == list(waiting.history)
        assert stored.history[-1].role == Role.ROLE_USER


@pytest.mark.asyncio
async def test_wrong_role_on_unsupported_continuation_is_omitted_from_history() -> None:
    from a2a.utils.errors import UnsupportedOperationError

    store = InMemoryTaskStore()
    async with service(approval_executor([]), store) as (client, _):
        paused = await send(client, "reserve")
        assert paused.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

    # A replacement handler without approval support rejects the staged follow-up.
    agent = Agent(name="worker", model=ScriptedModel([]))
    async with service(A2AExecutor(agent, run_config=CONFIG), store) as (client, _):
        message = new_text_message("rejected continuation", task_id=paused.id)
        message.metadata.update({"detail": "rejected metadata"})
        with pytest.raises(UnsupportedOperationError):
            await send(client, message)
        stored = await client.get_task(GetTaskRequest(id=paused.id), context=rpc_context())
        assert "rejected" not in str(stored.history)
        assert stored.history[0] == paused.history[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("suppress", [False, True])
async def test_cancel_before_approval_followup_starts(suppress: bool) -> None:
    staged = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    # The official handler has staged the follow-up but has not called execute() yet.
    class BeforeDispatch(ExecutionPlugin):
        async def before_execution(self, request_context: RequestContext) -> None:
            if request_context.current_task is not None:
                staged.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    if not suppress:
                        raise

    executor = approval_executor(calls)
    async with service(executor, plugins=SequentialPluginManager(BeforeDispatch())) as (client, _):
        first = await send(client, "reserve")
        assert first.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        # Preserve the rejected-role case and use a valid decision check for late dispatch.
        role = Role.ROLE_USER if suppress else Role.ROLE_AGENT
        message = new_text_message("canceled follow-up", task_id=first.id, role=role)
        message.metadata.update({"label": "private follow-up"})
        pending = asyncio.create_task(send(client, message))
        try:
            await asyncio.wait_for(staged.wait(), 3)
            canceled = await asyncio.wait_for(
                client.cancel_task(CancelTaskRequest(id=first.id), context=rpc_context()), 3
            )
            assert calls == ["prepare"]
            assert canceled.status.state == TaskState.TASK_STATE_CANCELED
            stored = await client.get_task(GetTaskRequest(id=first.id), context=rpc_context())
            assert stored.status.state == TaskState.TASK_STATE_CANCELED
            assert list(stored.history) == list(first.history)
            assert not stored.artifacts
        finally:
            release.set()
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancel_as_approval_is_saved() -> None:
    release = asyncio.Event()
    saved = asyncio.Event()

    @tool(needs_approval=True)
    async def reserve() -> str:
        raise AssertionError("Unexpected reservation")

    class Decisions:
        async def save(self, request: RequestContext, state: RunState[Any, Any]) -> None:
            await release.wait()
            saved.set()

        async def claim(self, request: RequestContext) -> RunState[Any, Any] | None:
            raise AssertionError("Unexpected resume")

    agent = Agent(
        name="worker",
        model=ScriptedModel([[function_call("reserve", {}, call_id="reserve-1")]]),
        tools=[reserve],
    )
    executor = A2AExecutor(agent, run_config=CONFIG, approvals=Decisions())
    async with service(executor) as (client, handler):
        task = await send(client, "reserve", return_immediately=True)

        async def cancel_on_save() -> None:
            # Wake on the save callback's last step, before the handler retires the producer.
            release.set()
            await saved.wait()
            canceled = await handler.on_cancel_task(
                CancelTaskRequest(id=task.id), ServerCallContext()
            )
            assert canceled and canceled.status.state == TaskState.TASK_STATE_CANCELED

        await asyncio.wait_for(cancel_on_save(), 3)
        stored = await client.get_task(GetTaskRequest(id=task.id), context=rpc_context())
        assert stored.status.state == TaskState.TASK_STATE_CANCELED and not stored.artifacts


@pytest.mark.asyncio
async def test_canceled_instructions_skip_output() -> None:
    outputs = []

    async def instructions(context: RunContextWrapper[Any], agent: Agent[Any]) -> str:
        lookup = asyncio.create_task(asyncio.Event().wait())
        lookup.cancel()
        await lookup
        return "Ready"

    def output(result: RunResult, request: RequestContext) -> list[Artifact]:
        outputs.append(result.final_output)
        return [new_text_artifact("Result", "finished")]

    agent = Agent(name="worker", instructions=instructions, model=ScriptedModel([]))
    executor = A2AExecutor(agent, run_config=CONFIG, output_mapper=output)
    async with service(executor) as (client, _):
        task = await send(client, "go")
        assert task.status.state == TaskState.TASK_STATE_FAILED
        assert not task.artifacts and not outputs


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
        task = await send(client, "reserve")
        assert task.status.state == TaskState.TASK_STATE_FAILED
        stored = await client.get_task(GetTaskRequest(id=task.id), context=rpc_context())
        assert stored.status.state == TaskState.TASK_STATE_FAILED
        assert not stored.artifacts


@pytest.mark.asyncio
async def test_default_output_modes() -> None:
    model = ScriptedModel([[assistant_message("yes")], [assistant_message("two")]])
    async with service(A2AExecutor(Agent(name="worker", model=model), run_config=CONFIG)) as (
        client,
        _,
    ):
        encoded = await send(client, "go", accepted_output_modes=["Application/JSON"])
        assert get_data_parts(encoded.artifacts[0].parts) == ["yes"]
        unsupported = await send(client, "go", accepted_output_modes=["image/png"])
        assert unsupported.status.state == TaskState.TASK_STATE_FAILED
        assert not unsupported.artifacts
        assert len(model.calls) == 1

    class Stock(BaseModel):
        count: int

    agent = Agent(
        name="worker", model=ScriptedModel([[assistant_message('{"count":7}')]]), output_type=Stock
    )
    async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, _):
        text = await send(client, "go", accepted_output_modes=["Text/Plain; charset=utf-8"])
        assert get_artifact_text(text.artifacts[0]) == '{"count": 7}'


@pytest.mark.asyncio
async def test_unsupported_output_mode_preserves_approval_and_streamed_artifacts() -> None:
    calls: list[str] = []
    saved: list[str] = []

    @tool(needs_approval=True)
    async def reserve() -> str:
        calls.append("reserve")
        return "reserved"

    model = ScriptedModel([[function_call("reserve", {}, call_id="order")]])
    agent = Agent(name="shop", tools=[reserve], model=model, tool_use_behavior="stop_on_first_tool")

    class Approvals:
        async def save(self, request: RequestContext, state: RunState[Any, Any]) -> None:
            saved.append(state.to_string())

        async def claim(self, request: RequestContext) -> RunState[Any, Any]:
            calls.append("claim")
            state = await RunState.from_string(agent, saved.pop())
            (pending,) = state.get_interruptions()
            state.approve(pending)
            return state

    class Draft(RunHooks[Any]):
        def __init__(self, publish: A2APublisher):
            self.publish = publish

        async def on_agent_start(self, context: Any, agent: Agent[Any]) -> None:
            calls.append("draft")
            await self.publish(new_text_artifact("Draft", "draft"))

    def prepare(request: RequestContext) -> A2ARunOptions[Any]:
        calls.append("prepare")
        return {"hooks": with_publisher(Draft)} if request.current_task is None else {}

    executor = A2AExecutor(agent, run_config=CONFIG, prepare=prepare, approvals=Approvals())
    async with service(executor) as (client, _):
        failed = await send(client, "reserve", accepted_output_modes=["image/png"])
        assert failed.status.state == TaskState.TASK_STATE_FAILED
        assert not calls and not model.calls and not saved and not failed.artifacts

        first = await send(client, "reserve")
        assert first.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        assert len(saved) == 1
        waiting = await send(client, "check", task_id=first.id, accepted_output_modes=["image/png"])
        assert waiting.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        assert "text/plain" in waiting.status.message.parts[0].text
        assert calls == ["prepare", "draft"] and len(saved) == 1 and len(model.calls) == 1

        followup = new_text_message("retry", role=Role.ROLE_USER, task_id=first.id)
        events = [
            event
            async for event in client.send_message_streaming(
                SendMessageRequest(
                    message=followup,
                    configuration=SendMessageConfiguration(
                        accepted_output_modes=["image/png", "Text/Plain; charset=utf-8"]
                    ),
                ),
                context=rpc_context(),
            )
        ]
        assert events[-1].status_update.status.state == TaskState.TASK_STATE_COMPLETED
        assert calls == ["prepare", "draft", "prepare", "claim", "reserve"]
        assert not saved
        done = await client.get_task(GetTaskRequest(id=first.id), context=rpc_context())
        assert done.status.state == TaskState.TASK_STATE_COMPLETED
        assert done.context_id == first.context_id
        assert [m.message_id for m in done.history].count(followup.message_id) == 1
        assert [get_artifact_text(a) for a in done.artifacts] == ["draft", "reserved"]


@pytest.mark.asyncio
async def test_prepared_publisher_and_structured_input() -> None:
    log: list[str] = []
    model = ScriptedModel([[assistant_message("private")]])
    agent = Agent(name="worker", model=model)

    async def items(message: Message) -> list[TResponseInputItem]:
        log.append("input")
        return [{"role": "user", "content": message.parts[0].text.upper()}]

    class Progress(RunHooks[Any]):
        def __init__(self, publish: A2APublisher):
            self.publish = publish

        async def on_agent_start(self, context: Any, agent: Agent[Any]) -> None:
            assert context.context is self.publish
            log.append("progress")
            await self.publish("Generating")
            log.append("preview")
            await self.publish(new_text_artifact("Preview", "preview", description="Public draft"))

    def bind(publish: A2APublisher) -> A2APublisher:
        with pytest.raises(RuntimeError, match="inactive"):
            publish("too soon")
        log.append("ready")
        return publish

    async def prepare(request: RequestContext) -> A2ARunOptions[Any]:
        log.append("prepare")
        return {"context": with_publisher(bind), "hooks": with_publisher(Progress)}

    def output(result: RunResult, request: RequestContext) -> list[Artifact]:
        log.append("output")
        return [new_text_artifact("Result", "finished"), new_text_artifact("Notes", "details")]

    executor = A2AExecutor(
        agent,
        run_config=CONFIG,
        prepare=prepare,
        input_mapper=items,
        output_mapper=output,
    )
    async with service(executor) as (client, handler):
        events = [
            event
            async for event in handler.on_message_send_stream(
                SendMessageRequest(message=new_text_message("go", role=Role.ROLE_USER)),
                ServerCallContext(),
            )
        ]
        assert log == ["input", "prepare", "ready", "progress", "preview", "output"]
        assert model.last_call and model.last_call.input[0]["content"] == "GO"
        assert isinstance(events[0], Task)
        assert isinstance(events[-1], TaskStatusUpdateEvent)
        assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
        assert "Generating" in str(events) and "private" not in str(events)
        updates = [e for e in events if isinstance(e, TaskArtifactUpdateEvent)]
        assert all(e.last_chunk and not e.append for e in updates)
        stored = await client.get_task(GetTaskRequest(id=events[0].id), context=rpc_context())
        assert [get_artifact_text(a) for a in stored.artifacts] == [
            "preview",
            "finished",
            "details",
        ]
        assert stored.artifacts[0].description == "Public draft"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["duplicate", "empty", "mapper"])
async def test_failed_final_batch_is_not_published(failure: str) -> None:
    agent = Agent(name="reports", model=ScriptedModel([[assistant_message("done")]]))

    def output(result: RunResult, request: RequestContext) -> list[Artifact]:
        artifact = new_text_artifact("Result", "done")
        if failure == "empty":
            return []
        if failure == "mapper":
            raise RuntimeError("private details")
        return [artifact, artifact] if failure == "duplicate" else [artifact]

    executor = A2AExecutor(agent, run_config=CONFIG, output_mapper=output)
    async with service(executor) as (client, _):
        task = await send(client, "report")
        assert task.status.state == TaskState.TASK_STATE_FAILED
        assert not task.artifacts and "private details" not in str(task)


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True])
async def test_concurrent_tool_publication_and_failure_conversion(duplicate: bool) -> None:
    both = asyncio.Event()
    started: list[str] = []
    publishers: list[A2APublisher] = []

    @tool
    async def report(ctx: RunContextWrapper[A2APublisher], name: str) -> str:
        started.append(name)
        if len(started) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 3)
        await ctx.context(
            new_text_artifact(name, name, artifact_id="shared" if duplicate else name)
        )
        return "private"

    model = ScriptedModel(
        [
            [function_call("report", {"name": n}, call_id=n) for n in ("a", "b")],
            [assistant_message("private summary")],
        ]
    )
    agent = Agent[A2APublisher](name="worker", model=model, tools=[report])

    def bind(publish: A2APublisher) -> A2APublisher:
        publishers.append(publish)
        return publish

    executor = A2AExecutor(
        agent,
        run_config=CONFIG,
        prepare=lambda request: {"context": with_publisher(bind)},
        output_mapper=lambda result, request: [],
    )
    async with service(executor) as (client, _):
        task = await send(client, "generate")
        assert "private" not in str(task)
        if duplicate:
            assert task.status.state == TaskState.TASK_STATE_FAILED
            assert len(task.artifacts) == 1
        else:
            assert task.status.state == TaskState.TASK_STATE_COMPLETED
            assert sorted(get_artifact_text(a) for a in task.artifacts) == ["a", "b"]
        with pytest.raises(RuntimeError, match="closed"):
            await publishers[0]("late")


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", ["progress", "final-artifact"])
async def test_cancel_bypasses_blocked_execution_plugin(blocked: str) -> None:
    sending = asyncio.Event()
    release = asyncio.Event()
    stopped = asyncio.Event()
    effects: list[str] = []

    class Exporter(ExecutionPlugin):
        async def on_execution_event(self, request_context: RequestContext, event: Event) -> None:
            if sending.is_set():
                effects.append("late event")
            elif (
                blocked == "progress"
                and isinstance(event, TaskStatusUpdateEvent)
                and event.status.HasField("message")
            ) or (blocked == "final-artifact" and isinstance(event, TaskArtifactUpdateEvent)):
                sending.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    # A best-effort exporter can abandon the export and return normally.
                    return

        async def after_execution(
            self, request_context: RequestContext, error: BaseException | None
        ) -> None:
            stopped.set()

    @tool
    async def report(ctx: RunContextWrapper[A2APublisher]) -> str:
        if blocked == "progress":
            await ctx.context("Working")
            effects.append("tool continued")
        return "done"

    agent = Agent[A2APublisher](
        name="worker",
        tools=[report],
        model=ScriptedModel([[function_call("report", {}, call_id="report")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    executor = A2AExecutor(
        agent,
        run_config=CONFIG,
        prepare=lambda request: {"context": with_publisher(lambda publish: publish)},
    )
    async with service(executor, plugins=SequentialPluginManager(Exporter())) as (client, _):
        task = await send(client, "go", return_immediately=True)
        try:
            await asyncio.wait_for(sending.wait(), 3)
            canceled = await asyncio.wait_for(
                client.cancel_task(CancelTaskRequest(id=task.id), context=rpc_context()), 3
            )
            assert canceled.status.state == TaskState.TASK_STATE_CANCELED
            await asyncio.wait_for(stopped.wait(), 3)
        finally:
            release.set()
        stored = await client.get_task(GetTaskRequest(id=task.id), context=rpc_context())
        assert stored.status.state == TaskState.TASK_STATE_CANCELED
        assert not stored.artifacts and not effects


@pytest.mark.asyncio
async def test_cancel_queued_report_prevents_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    from a2a.server.events.event_queue_v2 import EventQueueSource

    sending = asyncio.Event()
    release = asyncio.Event()
    converted = False
    enqueue = EventQueueSource.enqueue_event

    # Hold the first artifact at the handler queue while a second tool waits for publication.
    async def block_first(queue: EventQueueSource, event: Event) -> None:
        if isinstance(event, TaskArtifactUpdateEvent) and event.artifact.artifact_id == "first":
            sending.set()
            await release.wait()
        await enqueue(queue, event)

    monkeypatch.setattr(EventQueueSource, "enqueue_event", block_first)

    @tool
    async def first(ctx: RunContextWrapper[A2APublisher]) -> str:
        await ctx.context(new_text_artifact("first", "one", artifact_id="first"))
        return "sent"

    @tool
    async def second(ctx: RunContextWrapper[A2APublisher]) -> str:
        nonlocal converted
        await sending.wait()
        # Deliver the timeout cancellation at the next suspension, inside lock acquisition.
        task = asyncio.current_task()
        assert task is not None
        asyncio.get_running_loop().call_soon(task.cancel)
        try:
            await ctx.context(new_text_artifact("second", "two", artifact_id="second"))
        except asyncio.CancelledError:
            converted = True
            return "timed out"
        finally:
            release.set()
        raise AssertionError("Expected cancellation")

    model = ScriptedModel(
        [
            [function_call(name, {}, call_id=name) for name in ("first", "second")],
            [assistant_message("done")],
        ]
    )
    agent = Agent[A2APublisher](name="worker", model=model, tools=[first, second])

    executor = A2AExecutor(
        agent,
        run_config=CONFIG,
        prepare=lambda request: {"context": with_publisher(lambda publish: publish)},
        output_mapper=lambda result, request: [],
    )
    async with service(executor) as (client, _):
        task = await asyncio.wait_for(send(client, "generate"), 5)
        assert converted and len(model.calls) == 2
        assert task.status.state == TaskState.TASK_STATE_FAILED
        assert [a.artifact_id for a in task.artifacts] == ["first"]


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True])
async def test_approval_rebinds_publisher_and_retains_artifacts(duplicate: bool) -> None:
    publishers: list[A2APublisher] = []
    calls: list[str] = []
    saved: list[str] = []

    @tool(needs_approval=True)
    async def reserve(ctx: RunContextWrapper[A2APublisher]) -> str:
        await ctx.context("Reserving")
        return "reserved"

    model = ScriptedModel([[function_call("reserve", {}, call_id="order")]])
    agent = Agent[A2APublisher](
        name="shop", tools=[reserve], model=model, tool_use_behavior="stop_on_first_tool"
    )

    class Approvals:
        async def save(self, request: RequestContext, state: RunState[Any, Any]) -> None:
            calls.append("save")
            saved.append(state.to_string(context_serializer=lambda context: {}))

        async def claim(self, request: RequestContext) -> RunState[Any, Any]:
            calls.append("resume")
            state = await RunState.from_string(agent, saved.pop(), context_override={})
            (pending,) = state.get_interruptions()
            state.approve(pending)
            return state

    class Draft(RunHooks[A2APublisher]):
        async def on_agent_start(self, context: Any, agent: Agent[Any]) -> None:
            await context.context(new_text_artifact("Draft", "user", artifact_id="draft"))

    def bind(publish: A2APublisher) -> A2APublisher:
        publishers.append(publish)
        return publish

    def prepare(request: RequestContext) -> A2ARunOptions[A2APublisher]:
        calls.append("prepare")
        return {
            "context": with_publisher(bind),
            "hooks": Draft() if request.current_task is None else None,
        }

    def map_input(message: Message) -> str:
        calls.append("input")
        return message.parts[0].text

    def output(result: RunResult, request: RequestContext) -> list[Artifact]:
        calls.append("output")
        return [new_text_artifact("Final", "replaced", artifact_id="draft")] if duplicate else []

    executor = A2AExecutor(
        agent,
        run_config=CONFIG,
        prepare=prepare,
        approvals=Approvals(),
        input_mapper=map_input,
        output_mapper=output,
    )
    async with service(executor) as (client, _):
        first = await send(client, "reserve")
        assert first.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        assert calls == ["input", "prepare", "save"]
        with pytest.raises(RuntimeError, match="closed"):
            await publishers[0]("late")
        done = await send(client, "check", task_id=first.id)
        assert calls == ["input", "prepare", "save", "prepare", "resume", "output"]
        assert done.status.state == (
            TaskState.TASK_STATE_FAILED if duplicate else TaskState.TASK_STATE_COMPLETED
        )
        assert "Reserving" in str(done.history)
        assert [get_artifact_text(a) for a in done.artifacts] == ["user"]


@pytest.mark.asyncio
async def test_prepare_passes_through_an_application_owned_resource() -> None:
    @asynccontextmanager
    async def resource() -> AsyncIterator[str]:
        raise AssertionError("The application owns this resource")
        yield "unused"

    shared = resource()
    agent = Agent(name="worker", model=ScriptedModel([[assistant_message("ok")]]))

    def output(result: RunResult, request: RequestContext) -> list[Artifact]:
        assert result.context_wrapper.context is shared
        return [new_text_artifact("Result", "ok")]

    executor = A2AExecutor(
        agent, run_config=CONFIG, prepare=lambda request: {"context": shared}, output_mapper=output
    )
    async with service(executor) as (client, _):
        assert (await send(client, "go")).status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cancel_during",
    [
        "model",
        "sandbox-model",
        "sandbox-cleanup",
        "nested-cleanup",
        "timed-nested-cleanup",
        "timed-pre-stop",
    ],
)
async def test_cancel_and_shutdown_wait_for_runner_cleanup(cancel_during: str) -> None:
    from agents.sandbox import Manifest, SandboxAgent, SandboxRunConfig
    from agents.sandbox.session.sandbox_client import BaseSandboxClient
    from agents.sandbox.session.sandbox_session import SandboxSession
    from agents.sandbox.session.sandbox_session_state import SandboxSessionState
    from agents.testing import ModelCall, ModelStep, scripted_sandbox_session

    entered = asyncio.Event()
    stopping = asyncio.Event()
    release = asyncio.Event()
    order: list[str] = []
    executions: list[asyncio.Task[Any]] = []

    sandbox = cancel_during != "model"
    cancel_during_delete = cancel_during.endswith("-cleanup")
    cancel_during_hook = cancel_during == "timed-pre-stop"

    finish_hook = asyncio.Event()

    async def before_stop() -> None:
        entered.set()
        await finish_hook.wait()

    # A scripted session cannot block the client deletion that follows session shutdown.
    class Client(BaseSandboxClient[None]):
        backend_id = "scripted"
        supports_default_options = True

        async def create(
            self, *, snapshot: object = None, manifest: Manifest | None = None, options: None
        ) -> SandboxSession:
            session = self._wrap_session(scripted_sandbox_session(manifest=manifest))
            if cancel_during_hook:
                session.register_pre_stop_hook(before_stop)
            return session

        async def delete(self, session: SandboxSession) -> SandboxSession:
            stopping.set()
            await release.wait()
            order.append("sandbox")
            return session

        async def resume(self, state: SandboxSessionState) -> SandboxSession:
            raise AssertionError("Unexpected resume")

        def deserialize_session_state(self, payload: dict[str, object]) -> SandboxSessionState:
            raise AssertionError("Unexpected restore")

    async def respond(call: ModelCall) -> ModelStep:
        if not cancel_during_hook:
            entered.set()
        if cancel_during_delete or cancel_during_hook:
            order.append("producer")
            return ModelStep(output=[assistant_message("done")])
        try:
            await asyncio.Event().wait()
        finally:
            if not sandbox:
                stopping.set()
                await release.wait()
            order.append("producer")
        raise AssertionError("Expected cancellation")

    model = ScriptedModel([ModelStep.respond(respond)])
    agent: Agent[None] = (
        SandboxAgent(name="worker", model=model) if sandbox else Agent(name="worker", model=model)
    )
    if cancel_during == "nested-cleanup" or cancel_during.startswith("timed-"):
        delegate = agent.as_tool("delegate", "Delegate to the sandbox agent.")
        if cancel_during.startswith("timed-"):
            # Exercise the timeout wrapper without letting the deadline expire.
            delegate.timeout_seconds = 60
        agent = Agent(
            name="parent",
            tools=[delegate],
            model=ScriptedModel([[function_call("delegate", {"input": "wait"}, call_id="child")]]),
        )
    config = (
        RunConfig(tracing_disabled=True, sandbox=SandboxRunConfig(client=Client()))
        if sandbox
        else CONFIG
    )

    # Observe cancellation on the task the handler actually cancels.
    class ObservedExecutor(A2AExecutor):
        async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
            execution = asyncio.current_task()
            assert execution is not None
            executions.append(execution)
            await super().execute(context, event_queue)

    executor = ObservedExecutor(agent, run_config=config)
    async with service(executor) as (client, handler):
        task = await send(client, "wait", return_immediately=True)
        try:
            await asyncio.wait_for(entered.wait(), 3)
            if cancel_during_delete:
                await asyncio.wait_for(stopping.wait(), 3)
            cancel = asyncio.create_task(
                client.cancel_task(CancelTaskRequest(id=task.id), context=rpc_context())
            )
            await asyncio.wait_for(stopping.wait(), 3)
            await asyncio.wait_for(cancel, 3)
            # Handler shutdown can cancel the same execution a second time.
            shutdown = asyncio.create_task(handler.aclose())
            execution = executions[0]
            cancelling = getattr(execution, "cancelling", None)
            if cancelling is not None:

                async def shutdown_started() -> None:
                    while not shutdown.done() and cancelling() < 2:
                        await asyncio.sleep(0)

                await asyncio.wait_for(shutdown_started(), 3)
            else:
                # Python 3.10 has no cancellation counter.
                execution.cancel()
            assert not execution.done() and not shutdown.done()
        finally:
            finish_hook.set()
            release.set()
        await asyncio.wait_for(shutdown, 3)
        assert order == (["producer", "sandbox"] if sandbox else ["producer"])


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_during", ["model", "pre-stop", "upload", "model-then-hook"])
async def test_cancellation_does_not_start_sandbox_persistence(cancel_during: str) -> None:
    import io
    from pathlib import Path

    from agents.sandbox import Manifest, MemoryGenerateConfig, RemoteSnapshot, SandboxAgent
    from agents.sandbox.capabilities import Memory
    from agents.sandbox.errors import WorkspaceReadNotFoundError
    from agents.sandbox.session import Dependencies, SandboxSession
    from agents.sandbox.types import ExecResult
    from agents.testing import ModelCall, ModelStep
    from tests.sandbox._runtime_fakes import _FakeClient, _FakeSession, _sandbox_run_config

    entered = asyncio.Event()
    release = asyncio.Event()
    hook_started = asyncio.Event()
    events: list[str] = []
    files: dict[Path, bytes] = {}

    async def pause() -> None:
        entered.set()
        await release.wait()

    async def before_save() -> None:
        events.append("hook")
        if cancel_during == "pre-stop":
            await pause()
        elif cancel_during == "model-then-hook":
            hook_started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                events.append("interrupted")
                raise

    class Client(_FakeClient):
        async def create(self, **kwargs: Any) -> SandboxSession:
            session = await super().create(**kwargs)
            session.register_pre_stop_hook(before_save)
            return session

        async def delete(self, session: SandboxSession) -> SandboxSession:
            events.append("delete")
            return await super().delete(session)

    class Upload:
        async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
            events.append("upload")
            try:
                await pause()
            except asyncio.CancelledError:
                events.append("interrupted")
                raise

    # The scripted sandbox cannot suspend a snapshot upload during stop.
    class Session(_FakeSession):
        # Store rollouts in memory so cancellation remains independent of the host filesystem.
        async def mkdir(self, path: Path | str, **kwargs: Any) -> None:
            pass

        async def exec(self, *command: str | Path, **kwargs: Any) -> ExecResult:
            assert command[:2] == ("test", "-f")
            exists = self.normalize_path(Path(command[2])) in files
            return ExecResult(stdout=b"", stderr=b"", exit_code=0 if exists else 1)

        async def read(self, path: Path, *, user: object = None) -> io.BytesIO:
            key = self.normalize_path(path)
            if key not in files:
                raise WorkspaceReadNotFoundError(path=path, cause=FileNotFoundError())
            return io.BytesIO(files[key])

        async def write(self, path: Path, data: io.IOBase, *, user: object = None) -> None:
            files[self.normalize_path(path)] = data.read()

        async def stop(self) -> None:
            snapshot = RemoteSnapshot(id="test", client_dependency_key="upload")
            await snapshot.persist(
                io.BytesIO(b"data"), dependencies=Dependencies().bind_value("upload", Upload())
            )

    async def respond(call: ModelCall) -> ModelStep:
        if cancel_during in ("model", "model-then-hook"):
            await pause()
        return ModelStep(output=[assistant_message("done")])

    generator = ScriptedModel([[assistant_message("unexpected")]])
    memory = Memory(
        read=None,
        generate=MemoryGenerateConfig(phase_one_model=generator, phase_two_model=generator),
    )
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel([ModelStep.respond(respond)]),
        capabilities=[] if cancel_during == "upload" else [memory],
    )
    config = _sandbox_run_config(Client(Session(Manifest())))
    config.tracing_disabled = True
    async with service(A2AExecutor(agent, run_config=config)) as (client, handler):
        task = await send(client, "wait", return_immediately=True)
        try:
            await asyncio.wait_for(entered.wait(), 3)
            result = await asyncio.wait_for(
                client.cancel_task(CancelTaskRequest(id=task.id), context=rpc_context()), 3
            )
            assert result.status.state == TaskState.TASK_STATE_CANCELED
            if cancel_during == "model-then-hook":
                await asyncio.wait_for(hook_started.wait(), 3)
            # Shutdown must finish before the blocked hook or uploader is released.
            shutdown = asyncio.create_task(handler.aclose())
            try:
                await asyncio.wait_for(asyncio.shield(shutdown), 3)
            finally:
                release.set()
                await asyncio.wait_for(shutdown, 3)
        finally:
            release.set()
    # The pre-stop case must cancel pending generation after a successful rollout write.
    assert sum(path.suffix == ".jsonl" for path in files) == int(cancel_during == "pre-stop")
    assert not generator.calls
    expected = ["upload", "interrupted"] if cancel_during == "upload" else []
    if cancel_during == "model-then-hook":
        expected = ["interrupted"]
    assert events == ["hook", *expected, "delete"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_parent", [False, True], ids=["failure", "cancel"])
@pytest.mark.parametrize("save_started", [False, True])
async def test_nested_save_after_sibling_failure(
    save_started: bool,
    cancel_parent: bool,
) -> None:
    from unittest.mock import AsyncMock

    from agents import ComputerProvider, ComputerTool
    from agents.sandbox import Manifest, SandboxAgent
    from agents.sandbox.session import SandboxSession
    from agents.testing import ModelCall, ModelStep
    from tests.sandbox._runtime_fakes import _FakeClient, _FakeSession, _sandbox_run_config
    from tests.test_computer_tool_lifecycle import FakeComputer

    running = asyncio.Event()
    saving = asyncio.Event()
    disposing = asyncio.Event()
    finish_disposal = asyncio.Event()
    finish_save = asyncio.Event()
    events: list[str] = []

    async def respond(call: ModelCall) -> ModelStep:
        if save_started:
            return ModelStep(output=[assistant_message("child done")])
        running.set()
        await asyncio.Event().wait()
        raise AssertionError("Expected sibling cancellation")

    @tool(failure_error_function=None)
    async def fail() -> str:
        await (saving if save_started else running).wait()
        raise RuntimeError("Sibling failed")

    # Hold the child in an interruptible save beyond the scheduler's sibling cleanup wait.
    class Session(_FakeSession):
        async def stop(self) -> None:
            saving.set()
            try:
                await finish_save.wait()
            except asyncio.CancelledError:
                events.append("interrupted")
                raise

    class Client(_FakeClient):
        async def delete(self, session: SandboxSession) -> SandboxSession:
            events.append("deleted")
            return await super().delete(session)

    async def dispose(*, run_context: RunContextWrapper[Any], computer: FakeComputer) -> None:
        disposing.set()
        await finish_disposal.wait()
        events.append("disposed")

    provider = ComputerProvider[FakeComputer](
        create=AsyncMock(return_value=FakeComputer("screen")), dispose=dispose
    )
    child = SandboxAgent(
        name="child",
        model=ScriptedModel([ModelStep.respond(respond), [assistant_message("reused")]]),
    )
    parent = Agent(
        name="parent",
        tools=[child.as_tool("delegate", "Delegate."), fail],
        model=ScriptedModel(
            [
                [
                    function_call("delegate", {"input": "wait"}, call_id="child"),
                    function_call("fail", {}, call_id="sibling"),
                ]
            ]
        ),
    )
    if cancel_parent:
        parent.tools.append(ComputerTool(computer=provider))
    config = _sandbox_run_config(Client(Session(Manifest())))
    config.tracing_disabled = True
    async with service(A2AExecutor(parent, run_config=config)) as (client, handler):
        try:
            task = await asyncio.wait_for(send(client, "run", return_immediately=cancel_parent), 3)
            if cancel_parent:
                await asyncio.wait_for(disposing.wait(), 3)
                result = await client.cancel_task(
                    CancelTaskRequest(id=task.id), context=rpc_context()
                )
                assert result.status.state == TaskState.TASK_STATE_CANCELED
                finish_disposal.set()
            else:
                assert task.status.state == TaskState.TASK_STATE_FAILED
            assert saving.is_set() == save_started
            shutdown = asyncio.create_task(handler.aclose())
            try:
                await asyncio.wait_for(asyncio.shield(shutdown), 3)
                # The handler must have released the child before we unblock its save.
                assert events.count("deleted") == 1
                assert events.count("interrupted") == int(save_started)
                assert events.count("disposed") == int(cancel_parent)
            finally:
                finish_save.set()
                await asyncio.wait_for(shutdown, 3)
        finally:
            finish_disposal.set()
            finish_save.set()
    reuse_config = _sandbox_run_config(_FakeClient(_FakeSession(Manifest())))
    reuse_config.tracing_disabled = True
    result_after_cleanup = await Runner.run(child, "again", run_config=reuse_config)
    assert result_after_cleanup.final_output == "reused"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed", "canceled", "handled"])
async def test_sibling_failure_waits_for_child_cleanup(outcome: str) -> None:
    from agents.sandbox import Manifest, SandboxAgent
    from agents.sandbox.session import SandboxSession
    from agents.testing import ModelCall, ModelStep
    from tests.sandbox._runtime_fakes import _FakeClient, _FakeSession, _sandbox_run_config

    entered = asyncio.Event()
    deleting = asyncio.Event()
    release = asyncio.Event()
    deleted: list[SandboxSession] = []

    async def respond(call: ModelCall) -> ModelStep:
        entered.set()
        await asyncio.Event().wait()
        raise AssertionError("Expected sibling cancellation")

    # Hold provider deletion open after the sibling has stopped the child.
    class Client(_FakeClient):
        async def delete(self, session: SandboxSession) -> SandboxSession:
            deleting.set()
            await release.wait()
            result = await super().delete(session)
            deleted.append(session)
            return result

    @tool(failure_error_function=None)
    async def fail() -> str:
        await entered.wait()
        raise RuntimeError("Private sibling failure")

    child = SandboxAgent(name="child", model=ScriptedModel([ModelStep.respond(respond)]))
    model = ScriptedModel(
        [
            [
                function_call("delegate", {"input": "wait"}, call_id="child"),
                function_call("fail", {}, call_id="sibling"),
            ]
        ]
    )
    parent = Agent(name="group", tools=[child.as_tool("delegate", "Delegate."), fail], model=model)
    if outcome == "handled":
        # A parent can turn the child group's error into a successful tool result.
        group = parent.as_tool(
            "group", "Run both tools.", failure_error_function=lambda *_: "fallback"
        )
        model = ScriptedModel([[function_call("group", {"input": "wait"}, call_id="nested")]])
        parent = Agent(
            name="parent", tools=[group], model=model, tool_use_behavior="stop_on_first_tool"
        )
    model.enqueue([assistant_message("available")])
    config = _sandbox_run_config(Client(_FakeSession(Manifest())))
    config.tracing_disabled = True
    store = InMemoryTaskStore()
    async with service(A2AExecutor(parent, run_config=config), store) as (client, handler):
        stream = handler.on_message_send_stream(
            SendMessageRequest(message=new_text_message("run", role=Role.ROLE_USER)),
            ServerCallContext(),
        )
        first = await anext(stream)
        assert isinstance(first, Task)
        try:
            await asyncio.wait_for(deleting.wait(), 3)
            other = await asyncio.wait_for(send(client, "other"), 3)
            assert get_artifact_text(other.artifacts[0]) == "available"
            stored = await client.get_task(GetTaskRequest(id=first.id), context=rpc_context())
            assert stored.status.state == TaskState.TASK_STATE_WORKING
            if outcome == "canceled":
                canceled = await asyncio.wait_for(
                    client.cancel_task(CancelTaskRequest(id=first.id), context=rpc_context()), 3
                )
                assert canceled.status.state == TaskState.TASK_STATE_CANCELED
            assert not deleted
        finally:
            release.set()
        states = [
            event.status.state async for event in stream if isinstance(event, TaskStatusUpdateEvent)
        ]

    expected = {
        "failed": TaskState.TASK_STATE_FAILED,
        "canceled": TaskState.TASK_STATE_CANCELED,
        "handled": TaskState.TASK_STATE_COMPLETED,
    }[outcome]
    assert states == [TaskState.TASK_STATE_WORKING, expected]
    final = await store.get(first.id, ServerCallContext())
    assert final and final.status.state == expected
    assert len(deleted) == 1
    assert "Private sibling failure" not in str(final)
    assert [get_artifact_text(a) for a in final.artifacts] == (
        ["fallback"] if outcome == "handled" else []
    )


@pytest.mark.asyncio
async def test_shutdown_does_not_wait_for_agent_tools_in_an_application_task() -> None:
    from agents.testing import ModelCall, ModelStep

    entered = asyncio.Event()
    release = asyncio.Event()
    jobs: list[asyncio.Task[RunResult]] = []

    async def respond(call: ModelCall) -> ModelStep:
        entered.set()
        await release.wait()
        return ModelStep(output=[assistant_message("independent")])

    child = Agent(name="child", model=ScriptedModel([ModelStep.respond(respond)]))
    other = Agent(
        name="background",
        tools=[child.as_tool("delegate", "Delegate.")],
        model=ScriptedModel([[function_call("delegate", {"input": "go"}, call_id="other")]]),
        tool_use_behavior="stop_on_first_tool",
    )

    async def start_background(call: ModelCall) -> ModelStep:
        jobs.append(asyncio.create_task(Runner.run(other, "go", run_config=CONFIG)))
        await asyncio.Event().wait()
        raise AssertionError("Expected cancellation")

    agent = Agent(name="worker", model=ScriptedModel([ModelStep.respond(start_background)]))
    async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, handler):
        task = await send(client, "go", return_immediately=True)
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await client.cancel_task(CancelTaskRequest(id=task.id), context=rpc_context())
            shutdown = asyncio.create_task(handler.aclose())
            done, _ = await asyncio.wait([shutdown], timeout=3)
            assert done and not jobs[0].done()
        finally:
            release.set()
            results = await asyncio.wait_for(asyncio.gather(*jobs), 3)
        await shutdown
        assert results[0].final_output == "independent"


@pytest.mark.asyncio
async def test_cancel_during_computer_disposal() -> None:
    from unittest.mock import AsyncMock

    from agents import ComputerProvider, ComputerTool, Tool
    from tests.test_computer_tool_lifecycle import FakeComputer

    entered = asyncio.Event()
    release = asyncio.Event()
    finished: list[str] = []

    async def dispose(*, run_context: RunContextWrapper[Any], computer: FakeComputer) -> None:
        if not entered.is_set():
            entered.set()
            await release.wait()
        finished.append(computer.label)

    tools: list[Tool] = [
        ComputerTool(
            computer=ComputerProvider[FakeComputer](
                create=AsyncMock(return_value=FakeComputer(label)), dispose=dispose
            )
        )
        for label in ("one", "two")
    ]
    agent = Agent(name="worker", model=ScriptedModel([[assistant_message("done")]]), tools=tools)
    async with service(A2AExecutor(agent, run_config=CONFIG)) as (client, handler):
        task = await send(client, "use computers", return_immediately=True)
        try:
            await asyncio.wait_for(entered.wait(), 3)
            canceled = await client.cancel_task(
                CancelTaskRequest(id=task.id), context=rpc_context()
            )
            assert canceled.status.state == TaskState.TASK_STATE_CANCELED
        finally:
            release.set()
        await asyncio.wait_for(handler.aclose(), 3)
        assert sorted(finished) == ["one", "two"]


def test_invalid_run_config_is_rejected_before_serving() -> None:
    with pytest.raises(TypeError, match="Unknown run_config settings"):
        A2AExecutor(Agent(name="worker"), run_config={"tracing_disable": True})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    [
        pytest.param({"conversation_id": "private"}, id="unknown-option"),
        pytest.param({"session": "private-session-id"}, id="session-id"),
        pytest.param({"hooks": AgentHooks()}, id="agent-hooks"),
        pytest.param({"hooks": with_publisher(lambda _: AgentHooks())}, id="bound-agent-hooks"),
        pytest.param(
            {"context": with_publisher(lambda _: asyncio.Event().wait())}, id="async-factory"
        ),
    ],
)
async def test_invalid_setup_cannot_claim_an_approval(invalid: A2ARunOptions[Any]) -> None:
    # An untyped replacement worker can return values that violate the options contract.
    calls: list[str] = []
    async with service(approval_executor(calls, followup=invalid)) as (client, _):
        first = await send(client, "reserve")
        assert first.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        attempt = await send(client, "check", task_id=first.id)
        assert attempt.status.state == TaskState.TASK_STATE_FAILED
        assert "private" not in str(attempt) and not attempt.artifacts
        assert calls == ["prepare", "prepare"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["prepare", "factory", "claim", "timeout", "snapshot", "output", "save"]
)
async def test_only_explicit_pre_claim_failures_allow_retry(failure: str) -> None:
    from agents.extensions.a2a import A2AApprovalHandler

    effects: list[str] = []
    claims: list[str] = []
    saved: list[str] = []
    available = False

    @tool(needs_approval=True)
    async def reserve(ctx: RunContextWrapper[str]) -> str:
        effects.append(ctx.context)
        return "reserved"

    model = ScriptedModel(
        [[function_call("reserve", {}, call_id="reservation")], [assistant_message("unexpected")]]
    )
    agent = Agent[str](
        name="shop", tools=[reserve], model=model, tool_use_behavior="stop_on_first_tool"
    )

    class Decisions:
        async def save(self, request: RequestContext, state: RunState[Any, Any]) -> None:
            if failure == "save":
                raise A2ARetryableResumeError("private storage error")
            saved.append(state.to_string())

        async def claim(self, request: RequestContext) -> RunState[Any, Any]:
            claims.append("attempt")
            if not available:
                if failure == "claim":
                    raise A2ARetryableResumeError("private storage error")
                if failure == "timeout":
                    raise TimeoutError("private commit outcome unknown")
            if failure == "snapshot":
                # An untyped store adapter can return the private snapshot without restoring it.
                return cast(RunState[Any, Any], saved.pop())
            state = await RunState.from_string(agent, saved[0])
            (pending,) = state.get_interruptions()
            state.approve(pending)
            saved.pop()
            return state

    def bind(publish: A2APublisher) -> str:
        if not available and failure == "factory":
            raise A2ARetryableResumeError("private runtime error")
        return "restored"

    def prepare(request: RequestContext) -> A2ARunOptions[str]:
        if request.current_task is None:
            return {"context": "original"}
        if not available and failure == "prepare":
            raise A2ARetryableResumeError("private lookup error")
        return {"context": with_publisher(bind)}

    def output(result: RunResult, request: RequestContext) -> list[Artifact]:
        if failure == "output":
            raise A2ARetryableResumeError("private post-claim error")
        return [new_text_artifact("Order", result.final_output)]

    decisions: A2AApprovalHandler = Decisions()
    executor = A2AExecutor(
        agent, run_config=CONFIG, prepare=prepare, approvals=decisions, output_mapper=output
    )
    async with service(executor) as (client, _):
        first = await send(client, "reserve")
        if failure == "save":
            assert first.status.state == TaskState.TASK_STATE_FAILED
            assert "private" not in str(first) and not effects and not claims
            return
        assert first.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        attempt = await send(client, "check", task_id=first.id)
        assert "private" not in str(attempt)
        assert len(model.calls) == 1
        assert len(claims) == int(failure in ("claim", "timeout", "snapshot", "output"))
        if failure in ("timeout", "snapshot", "output"):
            assert attempt.status.state == TaskState.TASK_STATE_FAILED
            assert effects == (["restored"] if failure == "output" else [])
            return
        assert attempt.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        assert "Try again" in attempt.status.message.parts[0].text
        assert len(saved) == 1 and not effects
        available = True
        final = await send(client, "check again", task_id=first.id)
        assert final.status.state == TaskState.TASK_STATE_COMPLETED
        assert effects == ["restored"] and not saved and len(model.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["receipt", "save", None])
async def test_approval_after_a_protected_tool_has_run(failure: str | None) -> None:
    from a2a.utils.errors import UnsupportedOperationError

    effects: list[str] = []
    calls: list[str] = []
    pending: list[str] = []

    @tool(needs_approval=True)
    async def reserve() -> str:
        effects.append("reserved")
        return "private receipt"

    @tool(needs_approval=True)
    async def ship() -> str:
        effects.append("shipped")
        return "sent"

    class Receipts(RunHooks[None]):
        async def on_tool_end(self, context: Any, agent: Any, tool: Any, result: Any) -> None:
            if failure == "receipt":
                raise A2ARetryableResumeError("private receipt offline")

    model = ScriptedModel(
        [
            [
                function_call("reserve", {}, call_id="reservation"),
                function_call("ship", {}, call_id="shipping"),
            ],
            [assistant_message("done")],
        ]
    )
    agent = Agent(name="shop", tools=[reserve, ship], model=model)

    class Decisions:
        async def save(self, request: RequestContext, state: RunState[Any, Any]) -> None:
            calls.append("save")
            if failure == "save" and effects:
                raise A2ARetryableResumeError("private store offline")
            pending.append(state.to_string())

        async def claim(self, request: RequestContext) -> RunState[Any, Any]:
            state = await RunState.from_string(agent, pending.pop())
            name = "ship" if effects else "reserve"
            calls.append(name)
            state.approve(
                next(item for item in state.get_interruptions() if item.tool_name == name)
            )
            return state

    executor = A2AExecutor(
        agent,
        run_config=CONFIG,
        prepare=lambda request: {"hooks": Receipts()},
        approvals=Decisions(),
    )
    async with service(executor) as (client, _):
        task = await send(client, "order")
        assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        resumed = await send(client, "check", task_id=task.id)
        assert "private" not in str(resumed) and not resumed.artifacts
        assert effects == ["reserved"]
        if failure is None:
            assert resumed.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
            final = await send(client, "check again", task_id=task.id)
            assert final.status.state == TaskState.TASK_STATE_COMPLETED
            assert calls == ["save", "reserve", "save", "ship"]
            assert effects == ["reserved", "shipped"]
        else:
            assert resumed.status.state == TaskState.TASK_STATE_FAILED
            with pytest.raises(UnsupportedOperationError):
                await send(client, "retry", task_id=task.id)
            assert calls == ["save", "reserve"] + (["save"] if failure == "save" else [])
            assert effects == ["reserved"]
        assert not pending


@pytest.mark.asyncio
async def test_new_request_has_no_retryable_checkpoint() -> None:
    model = ScriptedModel([[assistant_message("unexpected")]])

    def prepare(request: RequestContext) -> A2ARunOptions[Any]:
        raise A2ARetryableResumeError("private lookup error")

    executor = A2AExecutor(Agent(name="shop", model=model), run_config=CONFIG, prepare=prepare)
    async with service(executor) as (client, _):
        task = await send(client, "reserve")
        assert task.status.state == TaskState.TASK_STATE_FAILED
        assert "private" not in str(task) and not model.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2])
async def test_turn_limit_with_callable_application_context(limit: int) -> None:

    @tool
    async def lookup(ctx: RunContextWrapper[Callable[[], str]]) -> str:
        return ctx.context()

    model = ScriptedModel(
        [[function_call("lookup", {}, call_id="stock")], [assistant_message("done")]]
    )
    agent = Agent[Callable[[], str]](name="shop", tools=[lookup], model=model)
    executor = A2AExecutor(
        agent,
        run_config={"tracing_disabled": True},
        max_turns=limit,
        prepare=lambda request: {"context": lambda: "seven"},
    )
    async with service(executor) as (client, _):
        task = await send(client, "check")
        assert task.status.state == (
            TaskState.TASK_STATE_FAILED if limit == 1 else TaskState.TASK_STATE_COMPLETED
        )
        assert len(model.calls) == limit
        if limit == 2:
            assert model.last_call and model.last_call.input[-1]["output"] == "seven"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["prepare", "claim"])
async def test_cancel_wins_over_retryable_resume_error(stage: str) -> None:
    entered = asyncio.Event()
    finished = asyncio.Event()
    claims: list[str] = []

    async def wait_for_cancel() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Simulate an application lookup converting an interruption into a retry signal.
            finished.set()
            raise A2ARetryableResumeError("private lookup failure") from None

    async def prepare(request: RequestContext) -> A2ARunOptions[Any]:
        if request.current_task is not None and stage == "prepare":
            await wait_for_cancel()
        return {}

    class Decisions:
        async def save(self, request: RequestContext, state: RunState[Any, Any]) -> None:
            pass

        async def claim(self, request: RequestContext) -> None:
            claims.append("attempt")
            await wait_for_cancel()

    @tool(needs_approval=True)
    async def reserve() -> str:
        raise AssertionError("Unexpected reservation")

    model = ScriptedModel([[function_call("reserve", {}, call_id="reserve")]])
    agent = Agent(name="shop", tools=[reserve], model=model)
    executor = A2AExecutor(agent, run_config=CONFIG, prepare=prepare, approvals=Decisions())
    async with service(executor) as (client, _):
        order = await send(client, "reserve")
        pending = asyncio.create_task(send(client, "check", task_id=order.id))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            canceled = await client.cancel_task(
                CancelTaskRequest(id=order.id), context=rpc_context()
            )
            assert canceled.status.state == TaskState.TASK_STATE_CANCELED
            await asyncio.wait_for(finished.wait(), 3)
            stored = await client.get_task(GetTaskRequest(id=order.id), context=rpc_context())
            assert stored.status.state == TaskState.TASK_STATE_CANCELED
            assert "private" not in str(stored) and len(model.calls) == 1
            assert claims == (["attempt"] if stage == "claim" else [])
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
