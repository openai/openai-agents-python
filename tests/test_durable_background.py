from __future__ import annotations

import asyncio
import gc
import json
import traceback
from collections.abc import Callable
from dataclasses import replace
from typing import Any, TypeVar
from unittest.mock import AsyncMock

import httpx
import httpx2
import pytest
from openai import AsyncOpenAI
from openai.types.responses import ResponseFailedEvent, ResponseTextDeltaEvent
from openai.types.responses.response_error import ResponseError
from websockets.exceptions import ConnectionClosedError

from agents import (
    Agent,
    GuardrailFunctionOutput,
    ModelBehaviorError,
    ModelRetryAdvice,
    ModelRetryAdviceRequest,
    ModelRetryNormalizedError,
    ModelSettings,
    OpenAIResponsesModel,
    OpenAIResponsesWSModel,
    RunConfig,
    RunContextWrapper,
    ToolErrorFormatterArgs,
    ToolGuardrailFunctionOutput,
    UserError,
    tool_namespace,
)
from agents.decorators import (
    input_guardrail,
    output_guardrail,
    tool,
    tool_input_guardrail,
    tool_output_guardrail,
)
from agents.extensions.durable_background import (
    BackgroundChat,
    BackgroundContext,
    BackgroundEvent,
    BackgroundStoreError,
    Conversation,
    DurableBackgroundAgents,
    DurableTask,
    RemoteTaskRef,
    StoredConversation,
    WorkQueue,
    request_user_input,
    start_remote_task,
)
from agents.mcp import MCPToolMetaContext
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext

from .mcp.helpers import FakeMCPServer
from .model_test_helpers import get_response_obj
from .utils.cancellation import task_expecting_cancellation

_T = TypeVar("_T")
_key = Conversation("customer", "chat")


class Store:
    """A second implementation of the contract, with deterministic lease expiry."""

    def __init__(self) -> None:
        self.now = 1_000.0
        self.rows: dict[Conversation, StoredConversation] = {}
        self.events: dict[Conversation, list[str]] = {}

    async def transact(
        self,
        key: Conversation | None,
        change: Callable[[StoredConversation], _T],
        *,
        queue: WorkQueue = "all",
    ) -> _T | None:
        if key is None:
            for candidate, row in self.rows.items():
                due = row.next_due(queue)
                if due is not None and due <= self.now:
                    key = candidate
                    break
            else:
                return None
        original = self.rows.get(key, StoredConversation(key, self.now))
        updated = replace(original, now=self.now, events=[])
        result = change(updated)
        events = self.events.setdefault(key, [])
        events.extend(updated.events)
        self.rows[key] = replace(updated, events=[], cursor=len(events))
        return result

    async def read_events(
        self, key: Conversation, *, after: int, limit: int
    ) -> list[tuple[int, str]]:
        return list(enumerate(self.events.get(key, [])[after : after + limit], start=after + 1))


async def authorize(key: Conversation) -> bool:
    return key == _key


def chat(service: DurableBackgroundAgents) -> BackgroundChat:
    return service.chat(account_id=_key.account_id, session_id=_key.session_id)


def supervisor(*steps: Any) -> Agent[BackgroundContext]:
    return Agent(name="assistant", model=ScriptedModel(list(steps)))


def read_result():
    return function_call("read_background_result", {}, call_id="report")


def last_output(call: ModelCall) -> Any:
    assert call.input[-1]["type"] == "function_call_output"
    return json.loads(call.input[-1]["output"])


async def test_busy_and_idle_supervisor_share_history_and_replay_one_reply() -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def upgrade(call: ModelCall):
        entered.set()
        await release.wait()
        return [assistant_message("Eligible.", item_id="upgrade")]

    main = ScriptedModel(
        [
            [
                function_call(
                    "start_background_task",
                    {"agent": "billing", "task": "Compare."},
                    call_id="bill",
                )
            ],
            [assistant_message("Checking.", item_id="ack")],
            ModelStep.respond(upgrade),
            [read_result()],
            [assistant_message("Roaming cost $12.", item_id="amount")],
            [assistant_message("Yes.", item_id="followup")],
        ]
    )
    specialist = ScriptedModel([[assistant_message("$12 for roaming.")]])
    service = DurableBackgroundAgents(
        Store(),
        Agent(name="assistant", model=main),
        [Agent(name="billing", model=specialist)],
        authorize=authorize,
    )
    first, second = chat(service), chat(service)
    turn = await first.send("Why was my bill higher?", request_id="a")
    assert turn == await second.send("Why was my bill higher?", request_id="a")
    with pytest.raises(UserError, match="different operation"):
        await second.send("Other input.", request_id="a")
    assert await service.run_once()
    checkpoint = (await first.events())[-1].cursor
    (task,) = await first.list_tasks()
    assert task.status == "queued"
    await second.send("Can I upgrade?", request_id="b")
    active = asyncio.create_task(service.run_once(queue="foreground"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert await service.run_once()
        assert not await service.run_once()
        assert [e.text for e in await second.events() if e.type == "reply"] == ["Checking."]
    finally:
        release.set()
        await active
    assert await service.run_once()
    events = await first.events(after=checkpoint)
    assert events == await second.events(after=checkpoint)
    assert [e.text for e in events if e.type == "reply"] == ["Eligible.", "Roaming cost $12."]
    assert [e.text for e in events if e.type == "text_delta"] == ["Eligible."]
    assert [e.task_id for e in events if e.type == "reply"] == [None, task.id]
    assert await first.events(after=events[-1].cursor) == []
    assert [t.name for t in main.calls[3].tools] == ["read_background_result"]
    assert last_output(main.calls[4])["output"] == "$12 for roaming."
    assert sum(item.get("role") == "user" for item in main.calls[4].input) == 2
    await second.send("Was it a single charge?", request_id="c")
    assert await service.run_once()
    assert str(main.calls[5].input).count("Roaming cost $12.") == 1
    main.assert_complete()
    specialist.assert_complete()


async def test_foreground_remains_available_when_every_specialist_slot_is_busy() -> None:
    started, stopped = asyncio.Event(), asyncio.Event()

    async def block(call: ModelCall):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return [assistant_message("unreachable")]

    service = DurableBackgroundAgents(
        Store(),
        supervisor([assistant_message("Available.")]),
        [Agent(name="slow", model=ScriptedModel([ModelStep.respond(block)]))],
        authorize=authorize,
        poll_interval=0.01,
    )
    client = chat(service)
    for name in ("first", "second"):
        await client.start("slow", name, request_id=name)

    worker = asyncio.create_task(service.run_worker(concurrency=2))

    async def read() -> BackgroundEvent:
        async for event in client.stream():
            if event.type == "reply":
                return event
        raise AssertionError("stream closed")

    try:
        await asyncio.wait_for(started.wait(), 5)
        run = await client.send("Hello?", request_id="third")
        event = await asyncio.wait_for(read(), 5)
        assert event.run_id == run and event.text == "Available."
        assert [t.status for t in await client.list_tasks()] == ["running", "queued"]
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    assert stopped.is_set()


async def test_lost_delivery_acknowledgment_never_regenerates_the_reply() -> None:
    store = Store()
    attempts: list[BackgroundEvent] = []
    inbox: dict[str, str | None] = {}

    async def deliver(key: Conversation, event: BackgroundEvent) -> None:
        assert key == _key
        attempts.append(event)
        inbox.setdefault(event.run_id, event.text)
        if len(attempts) <= 4:
            raise ConnectionError("Acknowledgment lost.")

    main = ScriptedModel([[read_result()], [assistant_message("Blue is back.")]])
    stock = ScriptedModel([[assistant_message("available")]])

    def worker() -> DurableBackgroundAgents:
        return DurableBackgroundAgents(
            store,
            Agent(name="assistant", model=main),
            [Agent(name="stock", model=stock)],
            authorize=authorize,
            deliver=deliver,
        )

    a, b = worker(), worker()
    ids = await asyncio.gather(
        *(chat(w).start("stock", "Check blue", request_id="restock-1") for w in (a, b))
    )
    assert ids[0] == ids[1]
    assert await a.run_once() and await b.run_once()
    assert await a.run_once()
    assert not await b.run_once()
    # A channel can stay offline longer than the agent retry budget.
    for delay in (1, 2, 4, 8):
        store.now += delay
        assert sum(await asyncio.gather(a.run_once(), b.run_once())) == 1
        assert not await b.run_once()
    alerts = [e for e in await chat(worker()).events() if e.type == "reply"]
    assert len(alerts) == 1 and attempts == alerts * 5
    assert [item["role"] for item in main.calls[0].input] == ["developer"]
    assert all(item.get("role") != "user" for item in main.calls[1].input)
    assert inbox == {alerts[0].run_id: "Blue is back."}
    assert [e.type for e in await chat(a).events()][-1] == "delivered"
    main.assert_complete()
    stock.assert_complete()


@pytest.mark.parametrize("approve", [True, False])
async def test_only_the_authenticated_user_can_resume_exact_requests(approve: bool) -> None:
    effects: list[str] = []

    @tool(needs_approval=True)
    async def buy(ctx: ToolContext[BackgroundContext], color: str) -> str:
        effects.append(ctx.context.account_id)
        return color

    model = ScriptedModel(
        [
            [
                function_call("buy", {"color": "blue"}, call_id="pay"),
                function_call("request_user_input", {"question": "Which line?"}, call_id="line"),
            ],
            [assistant_message("Resolved.")],
        ]
    )
    store = Store()

    def worker() -> DurableBackgroundAgents:
        return DurableBackgroundAgents(
            store,
            supervisor(),
            [Agent(name="shop", model=model, tools=[buy, request_user_input])],
            authorize=authorize,
        )

    service = worker()
    first, second = chat(service), chat(worker())
    task_id = await first.start("shop", "Shop", request_id="1", notify_parent=False)
    assert await service.run_once()
    task = await second.get(task_id)
    assert task is not None and task.status == "waiting" and not effects
    (approval,) = task.approvals
    (question,) = task.questions
    assert question.question == "Which line?" and json.loads(approval.arguments) == {
        "color": "blue"
    }
    assert all(e.text is None for e in await first.events())
    with pytest.raises(UserError):
        await first.approve(task_id, question.id)
    with pytest.raises(UserError):
        await first.answer(task_id, approval.id, "yes")
    with pytest.raises(PermissionError):
        await service.chat(account_id="other", session_id="chat").approve(task_id, approval.id)
    await first.answer(task_id, question.id, "Line one")
    assert not await service.run_once() and not effects
    for device in (first, second):
        if approve:
            await device.approve(task_id, approval.id)
        else:
            await device.reject(task_id, approval.id)
    with pytest.raises(UserError):
        await second.answer(task_id, question.id, "Line two")
    assert await worker().run_once()
    assert not await service.run_once()
    assert effects == (["customer"] if approve else [])
    assert "Line one" in str(model.calls[-1].input)
    model.assert_complete()


@pytest.mark.parametrize("question_in_namespace", [False, True])
async def test_question_and_same_named_action_keep_their_identity_on_resume(
    question_in_namespace: bool,
) -> None:
    @tool(name_override="request_user_input", needs_approval=True)
    async def protected(question: str) -> str:
        pytest.fail("A question must not grant approval for a different tool.")

    bare, grouped = (
        (protected, request_user_input)
        if question_in_namespace
        else (request_user_input, protected)
    )
    model = ScriptedModel(
        [
            [
                function_call(
                    "request_user_input",
                    {"question": "Which size?"},
                    call_id="question",
                    namespace="sales" if question_in_namespace else None,
                ),
                function_call(
                    "request_user_input",
                    {"question": "Ship it?"},
                    call_id="action",
                    namespace=None if question_in_namespace else "sales",
                ),
            ],
            [assistant_message("Resolved.")],
        ]
    )
    store = Store()

    def worker() -> DurableBackgroundAgents:
        tools = tool_namespace(name="sales", description="Customer", tools=[grouped])
        specialist = Agent[BackgroundContext](name="shop", model=model, tools=[bare, *tools])
        return DurableBackgroundAgents(store, supervisor(), [specialist], authorize=authorize)

    service = worker()
    client = chat(service)
    task_id = await client.start("shop", "Check", request_id="1", notify_parent=False)
    assert await service.run_once()
    waiting = await client.get(task_id)
    assert waiting and waiting.status == "waiting"
    (question,) = waiting.questions
    (approval,) = waiting.approvals
    assert question.question == "Which size?"
    assert json.loads(approval.arguments) == {"question": "Ship it?"}
    with pytest.raises(UserError):
        await client.answer(task_id, approval.id, "Large")
    await client.answer(task_id, question.id, "Large")
    await client.reject(task_id, approval.id)
    assert await worker().run_once()
    done = await client.get(task_id)
    assert done and done.status == "completed"
    assert "Large" in str(model.calls[-1].input)


async def test_disabled_question_cannot_authorize_a_same_named_mcp_action() -> None:
    server = FakeMCPServer()
    name = "request_user_input"
    arguments = {"question": "Which size?", "item": "blue shirt"}
    server.add_tool(
        name,
        {
            "type": "object",
            "properties": {key: {"type": "string"} for key in arguments},
            "required": list(arguments),
        },
    )
    store = Store()
    model = ScriptedModel(
        [[function_call(name, arguments, call_id="order")], [assistant_message("Ordered.")]]
    )

    def worker() -> DurableBackgroundAgents:
        local = replace(request_user_input, is_enabled=lambda ctx, agent: False)
        agent = Agent[BackgroundContext](
            name="shop",
            model=model,
            tools=[local],
            mcp_servers=[server],
            mcp_config={"tool_needs_approval": True},
        )
        return DurableBackgroundAgents(store, supervisor(), [agent], authorize=authorize)

    service = worker()
    client = chat(service)
    task_id = await client.start("shop", "Check", request_id="1", notify_parent=False)
    assert await service.run_once()
    task = await client.get(task_id)
    assert task and not task.questions
    (approval,) = task.approvals
    assert approval.tool == name and json.loads(approval.arguments) == arguments
    with pytest.raises(UserError):
        await client.answer(task_id, approval.id, "Large")
    replacement = worker()
    assert not await replacement.run_once()
    assert not server.tool_calls
    await client.approve(task_id, approval.id)
    assert await replacement.run_once()
    assert server.tool_calls == [name]


@pytest.mark.parametrize("interrupt", [False, True])
async def test_update_preserves_task_identity_and_rejects_late_results(interrupt: bool) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def first(call: ModelCall):
        entered.set()
        await release.wait()
        return [assistant_message("Original.", item_id="old")]

    model = ScriptedModel([ModelStep.respond(first), [assistant_message("Revised.")]])
    service = DurableBackgroundAgents(
        Store(),
        supervisor([assistant_message("Understood.")]),
        [Agent(name="draft", model=model)],
        authorize=authorize,
    )
    client = chat(service)
    await client.send("Context.", request_id="context")
    assert await service.run_once()
    task_id = await client.start("draft", "First", mode="fork", request_id="1", notify_parent=False)
    task = await client.get(task_id)
    assert task is not None
    previous = asyncio.create_task(service.run_once())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        for _ in range(2):
            await client.update(
                task_id, "Revise", request_id="2", strategy="interrupt" if interrupt else "enqueue"
            )
        if interrupt:
            assert await service.run_once()
        else:
            assert not await service.run_once()
    finally:
        release.set()
        await previous
    if not interrupt:
        assert await service.run_once()
    final = await client.get(task_id)
    assert final is not None and final.id == task.id and final.run_id != task.run_id
    assert final.output == "Revised."
    assert "Context." in str(model.calls[0].input)
    assert ("Original." in str(model.calls[1].input)) == (not interrupt)
    assert len([e for e in await client.events() if e.status == "completed"]) == 1
    model.assert_complete()


@pytest.mark.parametrize("outcome", ["saved", "late", "uncertain", "reconciled"])
async def test_remote_submission_recovers_or_requires_reconciliation(outcome: str) -> None:
    store = Store()
    entered = asyncio.Event()
    sent: list[str] = []
    remote = RemoteTaskRef("external-task", "external-chat")
    confirmed = outcome != "uncertain"
    reconciled = []

    async def reconcile(operation: str) -> RemoteTaskRef:
        reconciled.append(operation)
        return remote

    async def submit(operation: str) -> RemoteTaskRef:
        sent.append(operation)
        if outcome != "saved":
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if outcome != "late":
                    raise
        return remote

    @tool(failure_error_function=None)
    async def remote_billing(ctx: ToolContext[BackgroundContext]) -> str:
        ref = await start_remote_task(
            ctx, submit, reconcile=reconcile if outcome == "reconciled" else None
        )
        assert ref == remote
        if not entered.is_set():
            entered.set()
            await asyncio.Event().wait()
        return "$12"

    model = ScriptedModel(
        [
            [function_call("remote_billing", {}, call_id="read")],
            *([[assistant_message("Done.")]] if confirmed else []),
        ]
    )
    service = DurableBackgroundAgents(
        store,
        supervisor(),
        [Agent(name="billing", model=model, tools=[remote_billing])],
        authorize=authorize,
    )
    client = chat(service)
    task_id = await client.start("billing", "Read", request_id="1", notify_parent=False)
    first = asyncio.create_task(service.run_once())
    try:
        await asyncio.wait_for(entered.wait(), 5)
    finally:
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
    store.now += 60
    assert await service.run_once()
    task = await client.get(task_id)
    assert task is not None and len(sent) == 1
    assert task.status == ("completed" if confirmed else "failed")
    assert reconciled == (sent if outcome == "reconciled" else [])
    assert task.remote_tasks == ((remote,) if confirmed else ())
    assert task.unconfirmed == (() if confirmed else tuple(sent))
    assert all("external-" not in str(e.text) for e in await client.events())
    model.assert_complete()


async def test_supervisor_can_inspect_update_and_cancel_the_task_it_started() -> None:
    def control(name: str, **arguments: str):
        def respond(call: ModelCall):
            tasks = last_output(call)
            task_id = tasks[0]["task_id"] if isinstance(tasks, list) else tasks["task_id"]
            return [function_call(name, {"task_id": task_id, **arguments}, call_id=name)]

        return ModelStep.respond(respond)

    main = ScriptedModel(
        [
            [
                function_call(
                    "start_background_task",
                    {"agent": "search", "task": "Find blue."},
                    call_id="start",
                )
            ],
            [function_call("list_background_tasks", {}, call_id="list")],
            control("get_background_task_status"),
            control("update_background_task", instructions="Find green.", strategy="interrupt"),
            [function_call("list_background_tasks", {}, call_id="list-again")],
            control("cancel_background_task"),
            [assistant_message("Cancelled.")],
        ]
    )
    service = DurableBackgroundAgents(
        Store(),
        Agent(name="assistant", model=main),
        [Agent(name="search", model=ScriptedModel())],
        authorize=authorize,
    )
    client = chat(service)
    await client.send("Check and cancel", request_id="one")
    assert await service.run_once()
    assert not await service.run_once()
    (task,) = await client.list_tasks()
    assert task.status == "cancelled"
    assert last_output(main.calls[-1])["status"] == "cancelled"
    assert last_output(main.calls[3]) == {"task_id": task.id, "agent": "search", "status": "queued"}
    assert all("approve" not in tool.name for tool in main.calls[0].tools)
    main.assert_complete()


async def test_lost_commit_response_after_dispatch_reuses_the_same_task() -> None:
    class LostAck(Store):
        lost = False

        async def transact(
            self,
            key: Conversation | None,
            change: Callable[[StoredConversation], _T],
            *,
            queue: WorkQueue = "all",
        ) -> _T | None:
            result = await super().transact(key, change, queue=queue)
            if not self.lost and any(
                json.loads(e)["type"] == "task" for e in self.events.get(_key, [])
            ):
                self.lost = True
                raise BackgroundStoreError("Worker missed the dispatch acknowledgment.")
            return result

    store = LostAck()
    main = ScriptedModel(
        [
            [
                function_call(
                    "start_background_task",
                    {"agent": "stock", "task": "Check stock."},
                    call_id="start",
                )
            ],
            [assistant_message("Checking.")],
        ]
    )
    service = DurableBackgroundAgents(
        store,
        Agent(name="assistant", model=main),
        [Agent(name="stock", model=ScriptedModel())],
        authorize=authorize,
        max_tasks=1,
    )
    client = chat(service)
    await client.send("Check", request_id="1")
    with pytest.raises(BackgroundStoreError):
        await service.run_once()
    (before,) = await client.list_tasks()
    store.now += 60
    assert await service.run_once(queue="foreground")
    (after,) = await client.list_tasks()
    assert before == after
    assert last_output(main.calls[1])["task_id"] == before.id
    assert [e.text for e in await client.events() if e.type == "reply"] == ["Checking."]
    main.assert_complete()


@pytest.mark.parametrize("reject_first", [True, False], ids=["before", "after"])
async def test_specialist_can_guard_input_before_approval_and_after_restart(
    reject_first: bool,
) -> None:
    checks = 0

    @tool_input_guardrail
    def check(_data: Any) -> ToolGuardrailFunctionOutput:
        nonlocal checks
        checks += 1
        if reject_first or checks > 1:
            return ToolGuardrailFunctionOutput.reject_content("not available")
        return ToolGuardrailFunctionOutput.allow()

    @tool(needs_approval=True, tool_input_guardrails=[check])
    async def reserve() -> str:
        pytest.fail("The guard must prevent the reservation")

    model = ScriptedModel(
        [[function_call("reserve", {}, call_id="hold")], [assistant_message("Unavailable.")]]
    )
    store = Store()

    def worker() -> DurableBackgroundAgents:
        return DurableBackgroundAgents(
            store,
            supervisor(),
            [Agent(name="shop", model=model, tools=[reserve])],
            authorize=authorize,
            run_config=RunConfig(tool_execution={"pre_approval_tool_input_guardrails": True}),
        )

    service = worker()
    client = chat(service)
    task_id = await client.start("shop", "Reserve", request_id="1", notify_parent=False)
    assert await service.run_once()
    assert checks == 1
    if not reject_first:
        pending = await client.get(task_id)
        assert pending and pending.status == "waiting"
        await client.approve(task_id, pending.approvals[0].id)
        assert await worker().run_once()
        assert checks == 2
    task = await client.get(task_id)
    assert task and task.status == "completed" and not task.approvals
    assert model.last_call and model.last_call.input[-1]["output"] == "not available"
    model.assert_complete()


async def test_revoke_access_after_approval_before_the_worker_resumes() -> None:
    allowed = True
    effects = []

    async def check(key: Conversation) -> bool:
        return key == _key and allowed

    @tool(needs_approval=True)
    async def reserve() -> str:
        effects.append("reserved")
        return "done"

    model = ScriptedModel([[function_call("reserve", {}, call_id="reserve")]])
    worker = DurableBackgroundAgents(
        Store(),
        supervisor(),
        [Agent(name="shop", model=model, tools=[reserve])],
        authorize=check,
    )
    client = chat(worker)
    task_id = await client.start("shop", "Book", request_id="1")
    assert await worker.run_once()
    task = await client.get(task_id)
    assert task and task.status == "waiting"
    stream = client.stream()
    assert (await anext(stream)).status == "queued"
    await client.approve(task_id, task.approvals[0].id)
    allowed = False
    with pytest.raises(PermissionError):
        await anext(stream)
    with pytest.raises(PermissionError):
        await client.get(task_id)
    assert await worker.run_once()
    assert not await worker.run_once()
    allowed = True
    assert not effects
    assert all(e.type == "task" for e in await client.events())
    model.assert_complete()


async def test_guardrail_failure_after_an_effect_never_publishes_or_retries_the_output() -> None:
    writes = []

    @tool_output_guardrail
    def reject(data):
        return ToolGuardrailFunctionOutput.raise_exception()

    @tool(tool_output_guardrails=[reject], failure_error_function=None)
    async def reserve() -> str:
        writes.append("accepted")
        return "private merchant response"

    model = ScriptedModel([[function_call("reserve", {}, call_id="write")]])
    main = ScriptedModel([[read_result()], [assistant_message("I could not verify that.")]])
    service = DurableBackgroundAgents(
        Store(),
        Agent(name="assistant", model=main),
        [Agent(name="shop", model=model, tools=[reserve])],
        authorize=authorize,
    )
    client = chat(service)
    task_id = await client.start("shop", "Book", request_id="1")
    assert await service.run_once()
    task = await client.get(task_id)
    assert task and task.status == "failed" and task.output is None
    assert await service.run_once() and not await service.run_once()
    assert writes == ["accepted"]
    assert last_output(main.calls[-1]) == {"task_id": task_id, "agent": "shop", "status": "failed"}
    assert "private merchant" not in str(main.calls[-1].input)
    assert all("private merchant" not in (e.text or "") for e in await client.events())
    model.assert_complete()
    main.assert_complete()


@pytest.mark.parametrize("cancelled", [False, True], ids=["timeout", "cancelled_provider"])
@pytest.mark.parametrize("report", [False, True], ids=["specialist", "report"])
@pytest.mark.parametrize(
    ("decision", "failure_first"),
    [
        ("reject", True),
        ("reject", False),
        ("error", True),
        ("error", False),
        ("pass", True),
        ("pending", True),
        ("late_rejection", True),
        ("cleanup_error", True),
    ],
)
async def test_worker_retries_only_if_a_parallel_input_check_did_not_fail(
    cancelled: bool,
    report: bool,
    decision: str,
    failure_first: bool,
) -> None:
    started, checked = asyncio.Event(), asyncio.Event()
    effects = []

    @input_guardrail(run_in_parallel=True)
    async def check(ctx, agent, items):
        await started.wait()
        first = not checked.is_set()
        checked.set()
        if first and decision in ("pending", "late_rejection", "cleanup_error"):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if decision == "pending":
                    raise
                if decision == "cleanup_error":
                    raise ValueError("Releasing resources failed") from None
                return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)
        if first and decision == "error":
            raise ValueError("Cannot check input")
        return GuardrailFunctionOutput(
            output_info=None, tripwire_triggered=first and decision == "reject"
        )

    async def fail(call: ModelCall):
        started.set()
        if not failure_first or decision in ("pending", "late_rejection", "cleanup_error"):
            await checked.wait()
        if cancelled:
            response: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            response.cancel()
            await response
        raise TimeoutError("Transport failed")

    @tool
    async def lookup() -> str:
        effects.append("lookup")
        return "Ready."

    store = Store()
    read = read_result() if report else function_call("lookup", {}, call_id="read")
    model = ScriptedModel([ModelStep.respond(fail), [read], [assistant_message("Done.")]])
    guarded = Agent[BackgroundContext](
        name="guarded", model=model, tools=[lookup], input_guardrails=[check]
    )
    worker = supervisor([assistant_message("Ready.")]) if report else guarded
    service = DurableBackgroundAgents(
        store, guarded if report else supervisor(), [worker], authorize=authorize
    )
    client = chat(service)
    task_id = await client.start(worker.name, "Check", request_id="1", notify_parent=report)
    if report:
        assert await service.run_once()
    assert await asyncio.wait_for(service.run_once(), 3)
    store.now += 60
    retry = decision in ("pass", "pending", "cleanup_error")
    assert await asyncio.wait_for(service.run_once(), 3) is retry
    assert len(model.calls) == (3 if retry else 1)
    assert effects == (["lookup"] if retry and not report else [])
    if report:
        events = await client.events()
        assert events[-1].type == ("reply" if retry else "reply_failed")
        assert [e.text for e in events if e.type == "reply"] == (["Done."] if retry else [])
    else:
        task = await client.get(task_id)
        assert task and task.status == ("completed" if retry else "failed")


async def _await_cancelled_dependency() -> None:
    dependency: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    dependency.cancel()
    await dependency


def _interrupted_check(started: asyncio.Event):
    interrupted = False

    @input_guardrail(run_in_parallel=True)
    async def check(ctx, agent, items):
        nonlocal interrupted
        if not interrupted:
            await started.wait()
            interrupted = True
            await _await_cancelled_dependency()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    return check


@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize("failure_first", [False, True])
async def test_rejected_input_stays_failed_after_a_retryable_stream_error(
    failure_first: bool,
    interrupted: bool,
) -> None:
    started, rejected = asyncio.Event(), asyncio.Event()

    @input_guardrail(run_in_parallel=True)
    async def check(ctx, agent, items):
        await started.wait()
        deny = not rejected.is_set()
        rejected.set()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=deny)

    async def fail(call: ModelCall):
        started.set()
        if not failure_first:
            await rejected.wait()
        error = ResponseError(code="server_error", message="Busy")
        response = get_response_obj([]).model_copy(update={"status": "failed", "error": error})
        yield ResponseFailedEvent(response=response, sequence_number=0, type="response.failed")

    store = Store()
    model = ScriptedModel([ModelStep.stream(fail), [assistant_message("Must not retry.")]])
    checks = [_interrupted_check(started), check] if interrupted else [check]
    agent = Agent(name="assistant", model=model, input_guardrails=checks)
    service = DurableBackgroundAgents(store, agent, [supervisor()], authorize=authorize)
    client = chat(service)
    await client.send("Check", request_id="first")
    assert await asyncio.wait_for(service.run_once(), 3)
    store.now += 100
    assert not await service.run_once()
    assert len(model.calls) == 1
    assert [e.type for e in await client.events()] == ["reply_started", "reply_failed"]


@pytest.mark.parametrize("interrupted", [False, True])
async def test_rejection_closes_the_stream_before_releasing_the_next_turn(
    interrupted: bool,
) -> None:
    started, cleaning, release = (asyncio.Event() for _ in range(3))

    @input_guardrail(run_in_parallel=True)
    async def sibling(ctx, agent, items):
        if not release.is_set():
            try:
                await asyncio.Event().wait()
            finally:
                # A slow sibling must not delay stopping the provider.
                await release.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @input_guardrail(run_in_parallel=True)
    async def check(ctx, agent, items):
        await started.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=not release.is_set())

    async def wait_for_cancel(call: ModelCall):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    model = ScriptedModel([ModelStep.respond(wait_for_cancel), [assistant_message("Ready.")]])
    checks = [sibling, check]
    if interrupted:
        checks.insert(0, _interrupted_check(started))
    agent = Agent(name="assistant", model=model, input_guardrails=checks)
    service = DurableBackgroundAgents(Store(), agent, [supervisor()], authorize=authorize)
    client = chat(service)
    await client.send("Check", request_id="first")
    await client.send("Next", request_id="second")
    first = asyncio.create_task(service.run_once())
    try:
        await asyncio.wait_for(cleaning.wait(), 3)
        assert not first.done()
        assert not await service.run_once()
    finally:
        release.set()
        if not cleaning.is_set():
            first.cancel()
        await asyncio.gather(first, return_exceptions=True)
    assert first.result() and await service.run_once()
    events = await client.events()
    assert [e.type for e in events if e.type != "text_delta"] == [
        "reply_started",
        "reply_failed",
        "reply_started",
        "reply",
    ]
    assert events[-1].text == "Ready."


async def test_guarded_preview_and_rejected_reply_are_never_spoken_or_replayed() -> None:
    @output_guardrail
    def block(ctx: RunContextWrapper, agent: Agent, text: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    service = DurableBackgroundAgents(
        Store(),
        supervisor([assistant_message("Private.")]),
        [Agent(name="worker")],
        authorize=authorize,
        run_config=RunConfig(tracing_disabled=True, output_guardrails=[block]),
    )
    client = chat(service)
    await client.send("Question", request_id="1")
    assert await service.run_once()
    events = await client.events()
    assert [e.type for e in events] == ["reply_started", "reply_failed"]
    assert all(e.text is None for e in events)
    with pytest.raises(UserError):
        events[-1].speech_text()
    reply = BackgroundEvent(
        3, "reply", "reply", "work", None, "Ready. Task ID: aaaa0000-bbbb-1111-cccc-dddd22223333"
    )
    assert reply.speech_text() == "Ready."
    with pytest.raises(UserError):
        replace(reply, type="text_delta").speech_text()


async def test_cancel_fences_a_running_tool_before_another_call_or_notice() -> None:
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    @tool
    async def lookup() -> str:
        calls.append("lookup")
        started.set()
        await release.wait()
        return "Late result."

    model = ScriptedModel(
        [
            [
                function_call("lookup", {}, call_id="first"),
                function_call("lookup", {}, call_id="second"),
            ]
        ]
    )
    service = DurableBackgroundAgents(
        Store(),
        supervisor(),
        [Agent(name="shop", model=model, tools=[lookup])],
        authorize=authorize,
    )
    client = chat(service)
    task_id = await client.start("shop", "Check", request_id="1")
    work = asyncio.create_task(service.run_once())
    try:
        await asyncio.wait_for(started.wait(), 5)
        await client.cancel(task_id)
    finally:
        release.set()
        await work
    task = await client.get(task_id)
    assert task and task.status == "cancelled" and task.output is None
    assert not await service.run_once()
    assert calls == ["lookup"]
    model.assert_complete()


@pytest.mark.parametrize(
    ("stop", "late"),
    [
        ("timeout", "none"),
        ("timeout", "text"),
        ("timeout", "tool"),
        ("shutdown", "tool"),
        ("shutdown_with_deadline", "tool"),
    ],
)
async def test_stopped_attempt_cannot_start_new_work_or_commit_success(
    stop: str, late: str
) -> None:
    started = asyncio.Event()
    effects: list[str] = []

    @tool
    async def reserve() -> str:
        effects.append("reserved")
        return "Done."

    async def stall(call: ModelCall):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # A provider may finish the response even after receiving a stop request.
            if late == "text":
                return [assistant_message("Late.")]
            if late == "tool":
                return [function_call("reserve", {}, call_id="late")]
            raise
        raise AssertionError("The provider must be cancelled")

    model = ScriptedModel([ModelStep.respond(stall), [assistant_message("Reserved.")]])
    store = Store()
    service = DurableBackgroundAgents(
        store,
        supervisor(),
        [Agent(name="slow", tools=[reserve], model=model)],
        authorize=authorize,
        run_timeout={"shutdown": None, "timeout": 0.2, "shutdown_with_deadline": 5.0}[stop],
    )
    client = chat(service)
    task_id = await client.start("slow", "Check", request_id="1", notify_parent=False)
    worker = asyncio.create_task(service.run_once())
    await asyncio.wait_for(started.wait(), 3)
    if stop == "timeout":
        assert await asyncio.wait_for(worker, 3)
    else:
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker, 3)
    task = await client.get(task_id)
    assert task and task.output is None
    assert task.status == ("timed_out" if stop == "timeout" else "running")
    assert not effects and len(model.calls) == 1
    assert not await service.run_once()


@pytest.mark.parametrize("stop_during", ["run", "cleanup", "timeout_write"])
async def test_only_shutdown_before_the_deadline_allows_recovery(stop_during: str) -> None:
    started, cleaning, release, closed, writing = (asyncio.Event() for _ in range(5))
    timeout_first = stop_during != "run"

    class WaitingStore(Store):
        async def transact(
            self,
            key: Conversation | None,
            change: Callable[[StoredConversation], _T],
            *,
            queue: WorkQueue = "all",
        ) -> _T | None:
            if closed.is_set() and stop_during == "timeout_write" and not writing.is_set():
                writing.set()
                await release.wait()
            return await super().transact(key, change, queue=queue)

    async def stall(call: ModelCall):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            if stop_during != "timeout_write":
                await release.wait()
            closed.set()
        return [assistant_message("Late.")]

    store = WaitingStore()
    model = ScriptedModel([ModelStep.respond(stall), [assistant_message("Recovered.")]])
    service = DurableBackgroundAgents(
        store,
        supervisor(),
        [Agent(name="stock", model=model)],
        authorize=authorize,
        run_timeout=0.15,
    )
    client = chat(service)
    task_id = await client.start("stock", "Check", request_id="watch", notify_parent=False)
    worker = task_expecting_cancellation(service.run_once(), message="shutdown")
    try:
        await asyncio.wait_for(started.wait(), 3)
        if timeout_first:
            checkpoint = writing if stop_during == "timeout_write" else cleaning
            await asyncio.wait_for(checkpoint.wait(), 3)
        worker.cancel("shutdown")
        await asyncio.wait_for(cleaning.wait(), 3)
        # Neither stop signal should interrupt cleanup or change the first decision.
        done, _ = await asyncio.wait({worker}, timeout=0.05 if timeout_first else 0.2)
        assert not done
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker, 3)
    assert closed.is_set()
    store.now += 40
    assert await service.run_once() is (not timeout_first)
    task = await client.get(task_id)
    assert task and task.status == ("timed_out" if timeout_first else "completed")
    assert len(model.calls) == (1 if timeout_first else 2)


async def test_supervisor_can_only_fork_history_for_a_registered_recipient() -> None:
    def start(name: str):
        return function_call(
            "start_background_task", {"agent": name, "task": "Draft."}, call_id=name
        )

    personal = ScriptedModel([[assistant_message("Done.")]])
    isolated = ScriptedModel([[assistant_message("Done.")]])
    main = ScriptedModel(
        [
            [assistant_message("Remembered.", item_id="past")],
            [start("personal"), start("isolated")],
            [assistant_message("Checking.", item_id="present")],
        ]
    )
    service = DurableBackgroundAgents(
        Store(),
        Agent(name="assistant", model=main),
        [Agent(name="personal", model=personal), Agent(name="isolated", model=isolated)],
        authorize=authorize,
        fork_agents=["personal"],
    )
    client = chat(service)
    await client.send("Previous detail.", request_id="first")
    await client.send("Please draft two.", request_id="second")
    assert await service.run_once(queue="foreground")
    assert await service.run_once(queue="foreground")
    assert await service.run_once(queue="background")
    assert await service.run_once(queue="background")
    assert "Previous detail." in str(personal.calls[0].input)
    assert "Please draft two." in str(personal.calls[0].input)
    assert "Checking." not in str(personal.calls[0].input)
    assert isolated.calls[0].input == [{"role": "user", "content": "Draft."}]
    main.assert_complete()
    personal.assert_complete()
    isolated.assert_complete()


async def test_status_reports_pending_questions_without_exposing_approval_or_result() -> None:
    @tool(needs_approval=True)
    async def purchase(sku: str) -> str:
        return "Private receipt"

    model = ScriptedModel(
        [
            [
                function_call("purchase", {"sku": "secret SKU"}, call_id="order"),
                function_call("request_user_input", {"question": "Which size?"}, call_id="size"),
            ],
            [assistant_message("private result")],
        ]
    )

    def check(call: ModelCall):
        return [
            function_call(
                "get_background_task_status", {"task_id": task_id}, call_id=str(len(main.calls))
            )
        ]

    main = ScriptedModel(
        [
            ModelStep.respond(check),
            [assistant_message("Which size?", item_id="question")],
            ModelStep.respond(check),
            [assistant_message("Completed.", item_id="done")],
        ]
    )
    service = DurableBackgroundAgents(
        Store(),
        Agent(name="assistant", model=main),
        [Agent(name="shop", model=model, tools=[purchase, request_user_input])],
        authorize=authorize,
    )
    client = chat(service)
    task_id = await client.start("shop", "Buy", request_id="one", notify_parent=False)
    assert await service.run_once()
    await client.send("Status?", request_id="two")
    assert await service.run_once()
    assert last_output(main.calls[1]) == {
        "status": "waiting",
        "agent": "shop",
        "task_id": task_id,
        "questions": ["Which size?"],
        "approval_required": True,
    }
    task = await client.get(task_id)
    assert task
    await client.answer(task_id, task.questions[0].id, "private answer")
    await client.approve(task_id, task.approvals[0].id)
    assert await service.run_once()
    await client.send("Now?", request_id="three")
    assert await service.run_once()
    assert last_output(main.calls[-1]) == {
        "status": "completed",
        "agent": "shop",
        "task_id": task_id,
    }
    assert "private" not in str(main.calls[-1].input)
    assert "secret SKU" not in str(main.calls[-1].input)
    model.assert_complete()
    main.assert_complete()


def test_invalid_setup_fails_before_a_job_is_queued() -> None:
    @tool
    async def start_background_task() -> str:
        return "unreachable"

    @tool
    async def lookup() -> str:
        return "unreachable"

    assistant = supervisor()
    specialist: Agent[BackgroundContext] = Agent(name="specialist")
    retries = ModelSettings(retry={"max_retries": 2})
    for invalid in (
        lambda: DurableBackgroundAgents(
            Store(), assistant, [specialist.clone(model_settings=retries)], authorize=authorize
        ),
        lambda: DurableBackgroundAgents(
            Store(),
            assistant,
            [specialist],
            authorize=authorize,
            run_config=RunConfig(model_settings=retries),
        ),
        lambda: DurableBackgroundAgents(
            Store(), assistant.clone(tools=[lookup, lookup]), [specialist], authorize=authorize
        ),
        lambda: DurableBackgroundAgents(
            Store(), assistant, [specialist], authorize=authorize, fork_agents=["other"]
        ),
        lambda: DurableBackgroundAgents(
            Store(), assistant, [specialist, specialist], authorize=authorize
        ),
        lambda: DurableBackgroundAgents(
            Store(),
            assistant.clone(tools=[start_background_task]),
            [specialist],
            authorize=authorize,
        ),
        lambda: DurableBackgroundAgents(
            Store(), assistant.clone(tools=[request_user_input]), [specialist], authorize=authorize
        ),
        lambda: DurableBackgroundAgents(
            Store(),
            assistant,
            [specialist],
            authorize=authorize,
            run_config=RunConfig(tool_execution={"max_function_tool_concurrency": 2}),
        ),
    ):
        with pytest.raises(UserError):
            invalid()


@pytest.mark.parametrize("loss", ["cancel", "expire", "revoke", "replace"])
async def test_notice_rechecks_access_before_reading_private_output(loss: str) -> None:
    store = Store()
    allowed = True

    async def access(key: Conversation) -> bool:
        return allowed and key == _key

    async def lose_access(call: ModelCall):
        nonlocal allowed
        if loss == "cancel":
            await session.cancel(task_id)
        elif loss == "expire":
            store.now += 100
        elif loss == "replace":
            await session.update(task_id, "New check", request_id="change")
        else:
            allowed = False
        return [read_result()]

    main = ScriptedModel([ModelStep.respond(lose_access), [assistant_message("Private.")]])
    specialist = ScriptedModel([[assistant_message("Private charge.")]])
    service = DurableBackgroundAgents(
        store,
        Agent(name="assistant", model=main),
        [Agent(name="bill", model=specialist)],
        authorize=access,
    )
    session = chat(service)
    task_id = await session.start("bill", "Check", request_id="bill")
    assert await service.run_once() and await service.run_once()
    assert len(main.calls) == 1
    assert "Private charge." not in str(main.calls[0].input)
    allowed = True
    events = await session.events()
    assert not any(e.type == "reply" for e in events)
    if loss in ("cancel", "replace"):
        started, failed = (e for e in events if e.type.startswith("reply"))
        assert (started.type, failed.type) == ("reply_started", "reply_failed")
        assert started.run_id == failed.run_id


@pytest.mark.parametrize("loss", ["revoke", "cancel"])
@pytest.mark.parametrize("stage", ["model", "tool", "submit", "reconcile", "receipt", "delivery"])
async def test_worker_stops_after_losing_access_or_ownership(stage: str, loss: str) -> None:
    armed = False
    allowed = True
    checked = asyncio.Event()
    waiting = asyncio.Event()
    resume = asyncio.Event()
    calls: list[str] = []

    class BlockedStore(Store):
        async def transact(
            self,
            key: Conversation | None,
            change: Callable[[StoredConversation], _T],
            *,
            queue: WorkQueue = "all",
        ) -> _T | None:
            nonlocal allowed
            if armed and key is not None:
                if loss == "revoke":
                    allowed = False  # Permission expires before we can acquire the row.
                checked.set()
            return await super().transact(key, change, queue=queue)

    async def access(key: Conversation) -> bool:
        if loss == "cancel" and checked.is_set() and not waiting.is_set():
            waiting.set()
            await resume.wait()
        return allowed and key == _key

    def instructions(
        ctx: RunContextWrapper[BackgroundContext], agent: Agent[BackgroundContext]
    ) -> str:
        nonlocal armed
        armed = stage == "model"
        return "Check stock."

    @tool_input_guardrail
    def guard(data):
        nonlocal armed
        armed = stage == "tool"
        return ToolGuardrailFunctionOutput.allow()

    async def submit(operation: str) -> RemoteTaskRef:
        nonlocal allowed, armed
        calls.append("submit")
        if stage == "reconcile":
            armed = True
            allowed = loss != "revoke"
            raise ConnectionError("Lost receipt.")
        if stage == "receipt":
            armed = True
            allowed = loss != "revoke"
        return RemoteTaskRef("stock")

    async def reconcile(operation: str) -> RemoteTaskRef:
        calls.append("reconcile")
        return RemoteTaskRef("stock")

    @tool(tool_input_guardrails=[guard], failure_error_function=None)
    async def lookup(ctx: ToolContext[BackgroundContext]) -> str:
        nonlocal armed
        calls.append("tool")
        armed = stage == "submit"
        await start_remote_task(ctx, submit, reconcile=reconcile)
        if stage == "receipt":
            calls.append("continued after withdrawal")
        return "In stock."

    async def deliver(key: Conversation, event: BackgroundEvent) -> None:
        calls.append("delivery")

    model = ScriptedModel(
        [[function_call("lookup", {}, call_id="read")], [assistant_message("Done.")]]
    )
    worker = DurableBackgroundAgents(
        BlockedStore(),
        supervisor([read_result()], [assistant_message("In stock.")]),
        [Agent(name="stock", instructions=instructions, model=model, tools=[lookup])],
        authorize=access,
        deliver=deliver,
    )
    session = chat(worker)
    task_id = await session.start("stock", "Check", request_id="watch")
    if stage == "delivery":
        assert await worker.run_once() and await worker.run_once()
        armed = True
    work = asyncio.create_task(worker.run_once())
    try:
        if loss == "cancel":
            await asyncio.wait_for(waiting.wait(), 3)
            await session.cancel(task_id)
    finally:
        resume.set()
        assert await work

    assert (len(model.calls), calls) == {
        "model": (0, []),
        "tool": (1, []),
        "submit": (1, ["tool"]),
        "reconcile": (1, ["tool", "submit"]),
        "receipt": (1, ["tool", "submit"]),
        "delivery": (2, ["tool", "submit"]),
    }[stage]
    armed, allowed = False, True
    if stage == "delivery":
        assert (await session.events())[-1].type == "delivery_failed"
    else:
        task = await session.get(task_id)
        assert task and task.status == ("cancelled" if loss == "cancel" else "failed")
        if stage == "submit" and loss == "revoke":
            assert not task.unconfirmed
            await session.update(task_id, "Try again", request_id="retry")
        if stage == "reconcile":
            assert len(task.unconfirmed) == 1
        if stage == "receipt":
            assert not task.unconfirmed and task.remote_tasks == (RemoteTaskRef("stock"),)


@pytest.mark.parametrize("method", ["get", "list_tasks", "events", "stream"])
async def test_revoke_access_while_reading_private_data(method: str) -> None:
    armed = False
    allowed = True

    class BlockedStore(Store):
        async def transact(
            self,
            key: Conversation | None,
            change: Callable[[StoredConversation], _T],
            *,
            queue: WorkQueue = "all",
        ) -> _T | None:
            nonlocal allowed
            allowed = not armed
            return await super().transact(key, change, queue=queue)

        async def read_events(
            self, key: Conversation, *, after: int, limit: int
        ) -> list[tuple[int, str]]:
            nonlocal allowed
            allowed = not armed
            return await super().read_events(key, after=after, limit=limit)

    async def access(key: Conversation) -> bool:
        return allowed and key == _key

    private = "Private inventory result."
    worker = DurableBackgroundAgents(
        BlockedStore(),
        supervisor([read_result()], [assistant_message(private)]),
        [Agent(name="stock", model=ScriptedModel([[assistant_message(private)]]))],
        authorize=access,
    )
    session = chat(worker)
    task_id = await session.start("stock", "Check", request_id="watch")
    assert await worker.run_once() and await worker.run_once()
    stream = session.stream()
    if method == "stream":
        assert (await anext(stream)).status == "queued"
        allowed = False  # The client has read one event in a page with a private reply.
    armed = True
    with pytest.raises(PermissionError) as failure:
        if method == "get":
            await session.get(task_id)
        elif method == "list_tasks":
            await session.list_tasks()
        elif method == "stream":
            await anext(stream)
        else:
            await session.events()

    # Check raw event JSON and objects whose repr intentionally omits private text.
    def snapshot(value: Any) -> Any:
        return vars(value) if isinstance(value, (BackgroundEvent, DurableTask)) else None

    for frame, _ in traceback.walk_tb(failure.value.__traceback__):
        if frame.f_globals["__name__"].startswith("agents."):
            assert private not in json.dumps(dict(frame.f_locals), default=snapshot)


async def test_shutdown_during_lease_failure_cleanup_stops_the_worker() -> None:
    started, cleaning, release, closed = (asyncio.Event() for _ in range(4))

    class FailedRenewal(Store):
        async def transact(
            self,
            key: Conversation | None,
            change: Callable[[StoredConversation], _T],
            *,
            queue: WorkQueue = "all",
        ) -> _T | None:
            if started.is_set():
                if key is None:
                    raise AssertionError("Worker resumed polling during shutdown")
                raise BackgroundStoreError("Unavailable")
            return await super().transact(key, change, queue=queue)

    async def stall(call: ModelCall):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            closed.set()
        return [assistant_message("Late.")]

    model = ScriptedModel([ModelStep.respond(stall)])
    service = DurableBackgroundAgents(
        FailedRenewal(),
        supervisor(),
        [Agent(name="stock", model=model)],
        authorize=authorize,
        lease_seconds=0.3,
        poll_interval=0.01,
    )
    await chat(service).start("stock", "Check", request_id="watch", notify_parent=False)
    worker = task_expecting_cancellation(service.run_worker(concurrency=1), message="shutdown")
    try:
        await asyncio.wait_for(cleaning.wait(), 3)
        worker.cancel("shutdown")
        await asyncio.sleep(0)
    finally:
        release.set()
        if not cleaning.is_set():
            worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker, 3)
    assert closed.is_set()


@pytest.mark.parametrize("order", ["shutdown", "repeat", "timeout_first", "shutdown_first"])
async def test_worker_shutdown_drains_delivery_cleanup_once(order: str) -> None:
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()

    async def deliver(key: Conversation, event: BackgroundEvent) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            closed.set()

    service = DurableBackgroundAgents(
        Store(),
        supervisor([read_result()], [assistant_message("In stock.")]),
        [Agent(name="stock", model=ScriptedModel([[assistant_message("Available.")]]))],
        authorize=authorize,
        deliver=deliver,
        run_timeout=0.2 if order in ("timeout_first", "shutdown_first") else None,
    )
    await chat(service).start("stock", "Check", request_id="watch")
    assert await service.run_once() and await service.run_once()
    worker = task_expecting_cancellation(service.run_worker(concurrency=2), message="shutdown")
    try:
        await asyncio.wait_for(started.wait(), 3)
        if order != "timeout_first":
            worker.cancel("shutdown")
        await asyncio.wait_for(cleaning.wait(), 3)
        if order in ("repeat", "timeout_first"):
            worker.cancel("second" if order == "repeat" else "shutdown")
        if order == "shutdown_first":
            # Keep cleanup pending past the original deadline.
            done, _ = await asyncio.wait({worker}, timeout=0.25)
            assert not done
        else:
            await asyncio.sleep(0)
    finally:
        release.set()
        if not started.is_set():
            worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker, 3)
    assert closed.is_set()


@pytest.mark.parametrize("stop", ["disconnect", "revocation"])
async def test_reader_stops_the_producer_and_observes_a_late_stream_failure(stop: str) -> None:
    started = asyncio.Event()
    cleaned = asyncio.Event()
    release = asyncio.Event()
    allowed = True

    async def access(key: Conversation) -> bool:
        return allowed and key == _key

    async def stream(call: ModelCall):
        nonlocal allowed
        allowed = stop != "revocation"
        try:
            yield ResponseTextDeltaEvent(
                type="response.output_text.delta",
                item_id="answer",
                output_index=0,
                content_index=0,
                delta="Hi",
                logprobs=[],
                sequence_number=1,
            )
            started.set()
            await release.wait()
        finally:
            cleaned.set()
            raise RuntimeError("Stream cleanup failed")

    async def disconnect() -> None:
        nonlocal allowed
        worker = DurableBackgroundAgents(
            Store(),
            supervisor(ModelStep.stream(stream)),
            [Agent(name="stock")],
            authorize=access,
        )
        await chat(worker).send("Hello", request_id="one")
        reader = asyncio.create_task(worker.run_once())
        try:
            await asyncio.wait_for(started.wait(), 3)
            if stop == "disconnect":
                reader.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await reader
            else:
                # Losing access to a preview must stop a stalled stream without a disconnect.
                assert await asyncio.wait_for(reader, 3)
                allowed = True
                assert [e.type for e in await chat(worker).events()] == [
                    "reply_started",
                    "reply_failed",
                ]
        finally:
            release.set()
            if not reader.done():
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
        assert cleaned.is_set()

    errors: list[dict[str, Any]] = []
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _, context: errors.append(context))
    try:
        await disconnect()
        await asyncio.sleep(0)
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)
    assert not errors


@pytest.mark.parametrize(
    "result",
    [
        "ack",
        "late_ack",
        "withdraw",
        "decline",
        "decline_then_stop",
        "late_decline",
        "timeout_decline",
    ],
)
async def test_receipt_records_acknowledgment_or_withdrawal_once(result: str) -> None:
    store = Store()
    allowed = True
    attempts: list[str] = []
    started = asyncio.Event()

    async def access(key: Conversation) -> bool:
        return key == _key and allowed

    async def deliver(key: Conversation, event: BackgroundEvent) -> None:
        nonlocal allowed
        attempts.append(event.run_id)
        if len(attempts) > 1:
            return  # A retry would reach the receiver after the channel reopens.
        started.set()
        if result in ("decline", "decline_then_stop"):
            raise PermissionError("Channel declined.")
        if result == "withdraw":
            raise ConnectionError("No acknowledgment.")
        # The receiver accepts the alert. Access expires before the worker records the receipt.
        allowed = False
        if result in ("late_ack", "late_decline", "timeout_decline"):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if result != "late_ack":
                    raise PermissionError("Channel declined.") from None
                return  # The receiver confirms acceptance during shutdown.

    worker = DurableBackgroundAgents(
        store,
        supervisor([read_result()], [assistant_message("Back in stock.")]),
        [Agent(name="stock", model=ScriptedModel([[assistant_message("Available.")]]))],
        authorize=access,
        deliver=deliver,
        run_timeout=0.2 if result == "timeout_decline" else None,
    )
    session = chat(worker)
    task_id = await session.start("stock", "Check", request_id="watch")
    assert await worker.run_once() and await worker.run_once()
    reply = (await session.events())[-1]
    assert reply.type == "reply"
    if result in ("late_ack", "late_decline", "decline_then_stop"):
        delivery = asyncio.create_task(worker.run_once())
        await asyncio.wait_for(started.wait(), 3)
        delivery.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(delivery, 3)
    else:
        assert await worker.run_once()
    allowed = True
    if result == "withdraw":
        await session.cancel(task_id)
        await session.cancel(task_id)
    store.now += 120
    assert not await worker.run_once()
    assert attempts == [reply.run_id]
    events = await chat(worker).events(after=reply.cursor)
    assert [(e.type, e.run_id) for e in events] == [
        ("delivered" if result in ("ack", "late_ack") else "delivery_failed", reply.run_id)
    ]


@pytest.mark.parametrize("denial", ["before_start", "before_tool", "during_tool", "raised"])
async def test_denied_attempt_suppresses_only_its_own_notification(denial: str) -> None:
    allowed = True

    async def access(key: Conversation) -> bool:
        if denial == "raised" and not allowed:
            raise PermissionError("No longer allowed.")
        return key == _key and allowed

    performed = False

    @tool_input_guardrail
    def check(data):
        nonlocal allowed
        allowed = denial != "before_tool"
        return ToolGuardrailFunctionOutput.allow()

    @tool(tool_input_guardrails=[check])
    async def lookup() -> str:
        nonlocal allowed, performed
        performed = True
        allowed = False
        return "Private stock count."

    steps: list[Any] = [[assistant_message("Available.")]]
    if denial != "before_start":
        steps.insert(0, [function_call("lookup", {}, call_id="lookup")])
    worker = DurableBackgroundAgents(
        Store(),
        supervisor([read_result()], [assistant_message("Back in stock.")]),
        [Agent(name="stock", tools=[lookup], model=ScriptedModel(steps))],
        authorize=access,
    )
    session = chat(worker)
    task_id = await session.start("stock", "Check", request_id="watch")
    allowed = denial != "before_start"
    assert await worker.run_once()
    assert performed == (denial in {"during_tool", "raised"})
    allowed = True
    assert not await worker.run_once()
    task = await session.get(task_id)
    assert task and task.status == "failed"
    await session.update(task_id, "Check again.", request_id="again")
    assert await worker.run_once() and await worker.run_once()
    assert [e.text for e in await session.events() if e.type == "reply"] == ["Back in stock."]


@pytest.mark.parametrize("access_last", [False, True])
@pytest.mark.parametrize("raises", [False, True])
@pytest.mark.parametrize(("cancelled", "attempts"), [(False, 3), (True, 1), (True, 3)])
async def test_a_parallel_input_failure_cannot_mask_denied_access(
    access_last: bool, raises: bool, cancelled: bool, attempts: int
) -> None:
    admitting, checked = asyncio.Event(), asyncio.Event()
    deny = False
    denied = False
    delivered = []

    async def access(key: Conversation) -> bool:
        nonlocal denied
        if deny:
            admitting.set()
            if access_last:
                await checked.wait()
                await asyncio.sleep(0)
            denied = True
            if raises:
                raise PermissionError
            return False
        return key == _key

    def instructions(ctx, agent):
        nonlocal deny
        deny = not denied
        return "Check stock."

    @input_guardrail(run_in_parallel=True)
    async def guard(ctx, agent, items):
        if checked.is_set():
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)
        await admitting.wait()
        checked.set()
        if cancelled:
            await _await_cancelled_dependency()
        if raises:
            raise ValueError("Cannot validate")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    async def deliver(key: Conversation, event: BackgroundEvent) -> None:
        delivered.append(event.text)

    store = Store()
    model = ScriptedModel([[assistant_message("Available.")]])
    stock = Agent[BackgroundContext](
        name="stock", model=model, instructions=instructions, input_guardrails=[guard]
    )
    worker = DurableBackgroundAgents(
        store,
        supervisor([read_result()], [assistant_message("Back in stock.")]),
        [stock],
        authorize=access,
        deliver=deliver,
        max_attempts=attempts,
    )
    client = chat(worker)
    task_id = await client.start("stock", "Check", request_id="watch")
    assert await asyncio.wait_for(worker.run_once(), 3)
    assert denied and not model.calls
    deny = False
    failed = await client.get(task_id)
    assert failed and failed.status == "failed"
    store.now += 60
    assert not await worker.run_once()
    assert not delivered

    await client.update(task_id, "Check again.", request_id="again")
    assert await worker.run_once() and await worker.run_once() and await worker.run_once()
    assert delivered == ["Back in stock."]


@pytest.mark.parametrize("guardrail", [False, True])
async def test_specialist_failure_does_not_revoke_chat_access(guardrail: bool) -> None:
    @tool(failure_error_function=None)
    async def lookup() -> str:
        raise PermissionError("private service details")

    @output_guardrail
    async def check(ctx: RunContextWrapper, agent: Agent, text: Any) -> GuardrailFunctionOutput:
        raise PermissionError("private service details")

    step = (
        assistant_message("Private result.")
        if guardrail
        else function_call("lookup", {}, call_id="lookup")
    )
    service = DurableBackgroundAgents(
        Store(),
        supervisor([read_result()], [assistant_message("The lookup failed.")]),
        [
            Agent(
                name="stock",
                tools=[lookup],
                model=ScriptedModel([[step]]),
                output_guardrails=[check] if guardrail else [],
            )
        ],
        authorize=authorize,
    )
    session = chat(service)
    await session.start("stock", "Check", request_id="watch")
    assert await service.run_once() and await service.run_once()
    events = await session.events()
    assert [e.text for e in events if e.type == "reply"] == ["The lookup failed."]
    assert all("private" not in (e.text or "").lower() for e in events)


async def test_followup_preserves_already_committed_channel_delivery() -> None:
    delivered: list[BackgroundEvent] = []

    async def send(key: Conversation, event: BackgroundEvent) -> None:
        delivered.append(event)

    service = DurableBackgroundAgents(
        Store(),
        supervisor([read_result()], [assistant_message("First reply.")]),
        [Agent(name="stock", model=ScriptedModel([[assistant_message("Stock.")]]))],
        authorize=authorize,
        deliver=send,
    )
    session = chat(service)
    task = await session.start("stock", "Check", request_id="watch")
    assert await service.run_once() and await service.run_once()
    reply = (await session.events())[-1]
    assert reply.type == "reply"
    await session.update(task, "Check another store", request_id="different-store")
    assert await service.run_once(queue="background")
    assert delivered == [reply]


async def test_cancelled_delivery_does_not_cancel_the_worker() -> None:
    store = Store()
    attempts: list[str] = []

    async def deliver(key: Conversation, event: BackgroundEvent) -> None:
        attempts.append(event.run_id)
        if len(attempts) == 1:
            ack = asyncio.get_running_loop().create_future()
            ack.cancel()
            await ack

    service = DurableBackgroundAgents(
        store,
        supervisor([read_result()], [assistant_message("Stock.")], [assistant_message("Next.")]),
        [Agent(name="stock", model=ScriptedModel([[assistant_message("Stock.")]]))],
        authorize=authorize,
        deliver=deliver,
    )
    session = chat(service)
    await session.start("stock", "Check", request_id="watch")
    assert await service.run_once() and await service.run_once()
    assert await service.run_once()
    turn = await session.send("Next", request_id="question")
    assert await service.run_once()
    assert (await session.events())[-1].run_id == turn
    store.now += 100
    assert await service.run_once()
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert (await session.events())[-1].type == "delivered"


@pytest.mark.parametrize("during_sibling", [False, True])
@pytest.mark.parametrize("unavailable", [False, True])
async def test_a_declined_tool_stays_declined_across_worker_loss(
    during_sibling: bool, unavailable: bool
) -> None:
    store = Store()
    allowed = False
    calls: list[str] = []
    interrupted = asyncio.Event()

    @tool_input_guardrail
    def check(data):
        return (
            ToolGuardrailFunctionOutput.allow()
            if allowed
            else ToolGuardrailFunctionOutput.reject_content("declined")
        )

    def enabled(_context, _agent) -> bool:
        return allowed or not unavailable

    declined = "Tool 'hold' not found." if unavailable else "declined"

    @tool(is_enabled=enabled, tool_input_guardrails=[] if unavailable else [check])
    async def hold() -> str:
        calls.append("executed")
        return "accepted"

    @tool
    async def lookup() -> str:
        if not allowed:
            interrupted.set()
            await asyncio.Event().wait()
        return "available"

    async def stop(call: ModelCall):
        assert call.input[-1]["output"] == declined
        interrupted.set()
        await asyncio.Event().wait()

    def worker(model: ScriptedModel) -> DurableBackgroundAgents:
        return DurableBackgroundAgents(
            store,
            supervisor(),
            [Agent(name="stock", model=model, tools=[hold, lookup])],
            authorize=authorize,
            run_config=RunConfig(
                tracing_disabled=True, tool_not_found_behavior="return_error_to_model"
            ),
        )

    batch = [function_call("hold", {}, call_id="hold")]
    if during_sibling:
        batch.append(function_call("lookup", {}, call_id="lookup"))
    first = worker(ScriptedModel([batch, ModelStep.respond(stop)]))
    task_id = await chat(first).start("stock", "Hold", request_id="hold", notify_parent=False)
    work = asyncio.create_task(first.run_once())
    try:
        await asyncio.wait_for(interrupted.wait(), 3)
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)

    allowed = True
    store.now += 60
    model = ScriptedModel([[assistant_message("Finished.")]])
    second = worker(model)
    assert await second.run_once()
    assert calls == []
    assert model.last_call
    outputs = {
        item["call_id"]: item["output"]
        for item in model.last_call.input
        if item.get("type") == "function_call_output"
    }
    assert outputs == (
        {"hold": declined, "lookup": "available"} if during_sibling else {"hold": declined}
    )
    status = await chat(second).get(task_id)
    assert status and status.status == "completed"


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("path", ["specialist", "supervisor", "error", "normalized", "cleared"])
async def test_worker_does_not_replay_invalid_prompt_on_positive_advice(path: str) -> None:
    store = Store()
    attempts = 0

    class Provider(OpenAIResponsesModel):
        def get_retry_advice(self, request: ModelRetryAdviceRequest) -> ModelRetryAdvice:
            normalized = None
            if path == "normalized":
                normalized = ModelRetryNormalizedError(error_code="invalid_prompt")
            elif path == "cleared":
                normalized = ModelRetryNormalizedError(error_code=None)
            return ModelRetryAdvice(suggested=True, replay_safety="safe", normalized=normalized)

    def fail(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if path == "normalized":
            return httpx2.Response(503, json={"error": {"message": "failed"}})
        response = get_response_obj([]).model_dump(mode="json")
        response["status"] = "failed"
        response["error"] = {"code": "invalid_prompt", "message": "Rejected."}
        if path == "cleared":
            return httpx2.Response(400, json={"error": response["error"]})
        if path == "specialist":
            return httpx2.Response(200, json=response)
        event = (
            {"type": "error", "error": response["error"]}
            if path == "error"
            else {"type": "response.failed", "sequence_number": 0, "response": response}
        )
        return httpx2.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text=f"data: {json.dumps(event)}\n\n",
        )

    async with AsyncOpenAI(
        api_key="unused",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(fail), trust_env=False),
    ) as client:
        agent = Agent[BackgroundContext](name="stock", model=Provider("fixture", client))
        service = DurableBackgroundAgents(
            store, agent, [agent.clone(name="inventory")], authorize=authorize
        )
        session = chat(service)
        if path == "specialist":
            task_id = await session.start(
                "inventory", "Check", request_id="one", notify_parent=False
            )
        else:
            await session.send("Check", request_id="one")
        assert await service.run_once()
        store.now += 120
        assert not await service.run_once()
        assert attempts == 1
        if path == "specialist":
            task = await session.get(task_id)
            assert task and task.status == "failed"
        else:
            assert (await session.events())[-1].type == "reply_failed"


@pytest.mark.allow_call_model_methods
async def test_provider_retries_do_not_skip_an_access_check() -> None:
    store = Store()
    requests = 0

    async def allow(key: Conversation) -> bool:
        return key == _key and requests == 0

    async def fail(request: httpx2.Request) -> httpx2.Response:
        nonlocal requests
        requests += 1
        return httpx2.Response(
            503, json={"error": {"message": "offline"}}, headers={"retry-after-ms": "10"}
        )

    async with AsyncOpenAI(
        api_key="unused",
        max_retries=1,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(fail), trust_env=False),
    ) as client:
        service = DurableBackgroundAgents(
            store,
            supervisor(),
            [Agent(name="billing", model=OpenAIResponsesModel("fixture", client))],
            authorize=allow,
        )
        await chat(service).start("billing", "Check", request_id="check")
        assert await service.run_once()
        assert requests == 1
        store.now += 60
        assert await service.run_once()
        assert requests == 1


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    ("failure", "delay"),
    [
        ("cooldown", 30),
        ("do_not_retry", None),
        ("server_error", 1),
        ("invalid_prompt", None),
        ("stream_error", 1),
        ("custom_transient", 1),
        ("ended", 1),
        ("ended_refused", None),
        ("provider_limit", 1),
        ("incomplete", None),
        ("abort", None),
        ("timeout_status", 1),
        ("unsafe", None),
        ("normalized", 1),
    ],
)
async def test_worker_retries_transient_model_errors_at_the_permitted_time(
    failure: str, delay: int | None
) -> None:
    store = Store()
    attempts = 0

    class Provider(OpenAIResponsesModel):
        def get_retry_advice(self, request: ModelRetryAdviceRequest) -> ModelRetryAdvice | None:
            if failure in {"ended", "ended_refused"}:
                return ModelRetryAdvice(suggested=failure == "ended", replay_safety="safe")
            if failure == "provider_limit":
                return ModelRetryAdvice(suggested=request.attempt < 2)
            if failure in {"custom_transient", "incomplete"}:
                return ModelRetryAdvice(suggested=True, replay_safety="safe")
            if failure == "normalized":
                return ModelRetryAdvice(
                    suggested=True,
                    retry_after=30,
                    normalized=ModelRetryNormalizedError(retry_after=0),
                )
            if failure == "abort":
                return ModelRetryAdvice(
                    suggested=True, normalized=ModelRetryNormalizedError(is_abort=True)
                )
            if failure == "unsafe":
                return ModelRetryAdvice(suggested=True, replay_safety="unsafe")
            return super().get_retry_advice(request)

    def fail(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if failure in {"ended", "ended_refused"}:
            return httpx2.Response(
                200, headers={"Content-Type": "text/event-stream"}, text="data: [DONE]\n\n"
            )
        if failure == "cooldown":
            return httpx2.Response(
                429, headers={"Retry-After": "30"}, json={"error": {"message": "busy"}}
            )
        if failure in {"abort", "timeout_status"}:
            return httpx2.Response(408, json={"error": {"message": "try later"}})
        if failure == "do_not_retry":
            return httpx2.Response(
                503, headers={"x-should-retry": "false"}, json={"error": {"message": "stop"}}
            )
        response = get_response_obj([]).model_dump(mode="json")
        response["status"] = "failed"
        code = "server_error" if failure in {"unsafe", "normalized", "provider_limit"} else failure
        response["error"] = {
            "code": code,
            "message": "private details with server_error and network error",
        }
        event: dict[str, Any]
        if failure == "incomplete":
            response.update(
                status="incomplete", error=None, incomplete_details={"reason": "max_output_tokens"}
            )
            event = {"type": "response.incomplete", "sequence_number": 0, "response": response}
        elif failure == "stream_error":
            event = {"type": "error", "error": {"code": "rate_limit_exceeded", "message": "busy"}}
        else:
            event = {"type": "response.failed", "sequence_number": 0, "response": response}
        return httpx2.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text=f"event: {event['type']}\ndata: {json.dumps(event)}\n\n",
        )

    async with AsyncOpenAI(
        api_key="unused",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(fail), trust_env=False),
    ) as client:
        service = DurableBackgroundAgents(
            store,
            Agent(name="assistant", model=Provider("fixture", client)),
            [supervisor()],
            authorize=authorize,
            max_attempts=3 if failure == "provider_limit" else 2,
        )
        session = chat(service)
        await session.send("Check", request_id="one")
        assert await service.run_once()
        assert attempts == 1
        if delay is not None:
            store.now += delay - 0.5
            assert not await service.run_once()
            store.now += 0.5
            assert await service.run_once()
        store.now += 100
        assert not await service.run_once()
        assert attempts == (2 if delay else 1)
        events = await session.events()
        assert [e.type for e in events] == ["reply_started"] * attempts + ["reply_failed"]
        assert all(e.text is None for e in events)


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    "failure",
    ["disconnect", "server_is_overloaded", "rate_limit_exceeded", "server_error", "revoked"],
)
async def test_worker_rechecks_access_on_websocket_retry(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    store = Store()
    allowed = True
    response = get_response_obj([assistant_message("Available.")])
    complete = {
        "type": "response.completed",
        "sequence_number": 0,
        "response": response.model_dump(mode="json"),
    }
    good = AsyncMock(close_code=None)
    good.recv.return_value = json.dumps(complete)
    overloaded = AsyncMock(close_code=None)
    overloaded.recv.return_value = json.dumps({"type": "error", "error": {"code": failure}})
    first = (
        overloaded
        if failure not in {"disconnect", "revoked"}
        else ConnectionClosedError(None, None)
    )
    connect = AsyncMock(side_effect=[first, good])

    async def access(key: Conversation) -> bool:
        return allowed

    async with AsyncOpenAI(
        api_key="unused", http_client=httpx2.AsyncClient(trust_env=False)
    ) as client:
        model = OpenAIResponsesWSModel("fixture", client)
        monkeypatch.setattr(model, "_open_websocket_connection", connect)
        service = DurableBackgroundAgents(
            store,
            Agent(name="assistant", model=model),
            [supervisor()],
            authorize=access,
            max_attempts=2,
        )
        session = chat(service)
        try:
            await session.send("Check", request_id="one")
            assert await service.run_once()
            assert connect.await_count == 1
            allowed = failure != "revoked"
            store.now += 1
            assert await service.run_once()
            assert not await service.run_once()
            assert good.send.await_count == int(allowed)
            allowed = True
            messages = await session.events()
            assert [(e.type, e.text) for e in messages if e.type in {"reply", "reply_failed"}] == (
                [("reply_failed", None)] if failure == "revoked" else [("reply", "Available.")]
            )
        finally:
            await model.close()


async def test_provider_attempts_follow_the_checkpoint_across_workers() -> None:
    store = Store()
    attempts: list[int] = []
    calls = 0

    class Provider(ScriptedModel):
        def get_retry_advice(self, request: ModelRetryAdviceRequest) -> ModelRetryAdvice:
            attempts.append(request.attempt)
            return ModelRetryAdvice(suggested=request.attempt < 2, replay_safety="safe")

    @tool
    async def lookup() -> str:
        nonlocal calls
        calls += 1
        return "Stock checked."

    def worker(*steps: Any) -> DurableBackgroundAgents:
        specialist = Agent[BackgroundContext](
            name="stock", model=Provider(list(steps)), tools=[lookup]
        )
        return DurableBackgroundAgents(
            store, supervisor(), [specialist], authorize=authorize, max_attempts=3
        )

    failed = ModelStep.raise_error(ModelBehaviorError("Temporary provider failure."))
    first = worker(failed)
    session = chat(first)
    task_id = await session.start("stock", "Check", request_id="one", notify_parent=False)
    assert await first.run_once()
    store.now += 1
    assert await worker([function_call("lookup", {}, call_id="lookup")], failed).run_once()
    store.now += 1
    assert await worker(failed).run_once()
    store.now += 30
    assert not await worker(failed).run_once()
    task = await session.get(task_id)
    assert task and task.status == "failed"
    assert calls == 1
    assert attempts == [1, 1, 2]


@pytest.mark.parametrize(
    ("error", "retry"),
    [
        (httpx.ReadError("legacy"), True),
        (httpx2.ReadError("native"), True),
        (httpx2.ReadTimeout("read"), True),
        (RuntimeError("Customer mentioned a network error."), False),
    ],
)
async def test_worker_recognizes_transport_failures_without_matching_message_text(
    error: Exception, retry: bool
) -> None:
    store = Store()
    specialist = Agent[BackgroundContext](
        name="stock",
        model=ScriptedModel([ModelStep.raise_error(error), [assistant_message("Available.")]]),
    )
    worker = DurableBackgroundAgents(store, supervisor(), [specialist], authorize=authorize)
    session = chat(worker)
    task_id = await session.start("stock", "Check", request_id="check", notify_parent=False)
    assert await worker.run_once()
    store.now += 1
    assert await worker.run_once() is retry
    task = await session.get(task_id)
    assert task and task.status == ("completed" if retry else "failed")


@pytest.mark.parametrize(
    ("first_approval", "second_approval"), [(False, False), (True, True), (False, True)]
)
async def test_completed_errors_survive_worker_loss_during_the_next_formatter(
    first_approval: bool, second_approval: bool
) -> None:
    store = Store()
    paused = asyncio.Event()
    restarted = False
    attempts: list[str] = []
    completed: list[str] = []

    @tool(needs_approval=first_approval, is_enabled=lambda ctx, agent: first_approval or restarted)
    async def hold() -> str:
        attempts.append("hold")
        return "Reserved."

    @tool(needs_approval=True)
    async def order() -> str:
        attempts.append("order")
        return "Ordered."

    async def format_error(error: ToolErrorFormatterArgs[Any]) -> str:
        if error.call_id == "second" and not restarted:
            paused.set()
            await asyncio.Event().wait()
        completed.append(error.call_id)
        return f"Declined {len(completed)}"

    def worker(model: ScriptedModel) -> DurableBackgroundAgents:
        return DurableBackgroundAgents(
            store,
            supervisor(),
            [Agent(name="stock", model=model, tools=[hold, order])],
            authorize=authorize,
            run_config=RunConfig(
                tracing_disabled=True,
                tool_not_found_behavior="return_error_to_model",
                tool_error_formatter=format_error,
            ),
        )

    first = worker(
        ScriptedModel(
            [
                [
                    function_call("hold", {}, call_id="first"),
                    function_call("order" if second_approval else "missing", {}, call_id="second"),
                ]
            ]
        )
    )
    session = chat(first)
    task_id = await session.start("stock", "Check", request_id="lookup", notify_parent=False)
    if second_approval:
        assert await asyncio.wait_for(first.run_once(), 3)
        task = await session.get(task_id)
        assert task and len(task.approvals) == (2 if first_approval else 1)
        for approval in task.approvals:
            await session.reject(task_id, approval.id)
    work = asyncio.create_task(first.run_once())
    try:
        await asyncio.wait_for(paused.wait(), 3)
        assert completed == ["first"]
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)

    restarted = True
    store.now += 60
    model = ScriptedModel([[assistant_message("Done.")]])
    assert await worker(model).run_once()
    assert attempts == []
    assert completed == ["first", "second"]
    assert model.last_call
    assert [
        (item["call_id"], item["output"])
        for item in model.last_call.input
        if item.get("type") == "function_call_output"
    ] == [("first", "Declined 1"), ("second", "Declined 2")]


@pytest.mark.parametrize("pre_approval", [False, True])
async def test_recover_only_unfinished_local_mcp_approvals(pre_approval: bool) -> None:
    store = Store()
    started = asyncio.Event()

    async def pause_second(ctx: MCPToolMetaContext) -> None:
        if ctx.tool_name == "ship":
            started.set()
            await asyncio.Event().wait()

    def worker(server: FakeMCPServer, model: ScriptedModel) -> DurableBackgroundAgents:
        server.add_tool("hold", {})
        server.add_tool("ship", {})
        return DurableBackgroundAgents(
            store,
            supervisor(),
            [
                Agent(
                    name="stock",
                    model=model,
                    mcp_servers=[server],
                    mcp_config={"tool_needs_approval": True},
                )
            ],
            authorize=authorize,
            run_config=RunConfig(tool_execution={"pre_approval_tool_input_guardrails": True})
            if pre_approval
            else None,
        )

    original = FakeMCPServer(tool_meta_resolver=pause_second)
    first = worker(
        original,
        ScriptedModel(
            [
                [
                    function_call("hold", {}, call_id="hold"),
                    function_call("ship", {}, call_id="ship"),
                ]
            ]
        ),
    )
    session = chat(first)
    task_id = await session.start("stock", "Order", request_id="order", notify_parent=False)
    assert await first.run_once()
    task = await session.get(task_id)
    assert task and len(task.approvals) == 2
    for approval in task.approvals:
        await session.approve(task_id, approval.id)
    work = asyncio.create_task(first.run_once())
    try:
        await asyncio.wait_for(started.wait(), 3)
        assert original.tool_calls == ["hold"]
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)

    store.now += 60
    replacement = FakeMCPServer()
    model = ScriptedModel([[assistant_message("Shipped.")]])
    second = worker(replacement, model)
    assert await second.run_once()
    waiting = await session.get(task_id)
    assert waiting and [item.tool for item in waiting.approvals] == ["ship"]
    assert not replacement.tool_calls
    assert waiting.approvals[0].id not in {item.id for item in task.approvals}
    await session.approve(task_id, waiting.approvals[0].id)
    assert await second.run_once()
    finished = await session.get(task_id)
    assert finished and finished.output == "Shipped."
    assert replacement.tool_calls == ["ship"]
    assert model.last_call
    assert [
        item["call_id"]
        for item in model.last_call.input
        if item.get("type") == "function_call_output"
    ] == ["hold", "ship"]
