from __future__ import annotations

import traceback
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openai.types.responses import ResponseReasoningItem
from openai.types.responses.response_output_item import McpApprovalRequest

from agents import Agent, HostedMCPTool, ModelSettings, RunConfig, Runner, RunState, handoff
from agents.extensions.memory.async_sqlite_session import AsyncSQLiteSession
from agents.handoffs import HandoffInputData
from agents.items import TResponseInputItem
from agents.memory import OpenAIResponsesCompactionSession, Session, SessionSettings, SQLiteSession
from agents.memory.session import SessionABC
from agents.result import RunResult, RunResultStreaming
from agents.run_config import CallModelData, ModelInputData
from agents.run_context import RunContextWrapper
from agents.testing import ModelStep, ScriptedModel
from tests.model_test_helpers import get_exact_output_stream_step
from tests.test_responses import (
    get_function_tool,
    get_function_tool_call,
    get_handoff_tool_call,
    get_text_message,
)
from tests.utils.simple_session import IdStrippingSession, SimpleListSession

pytestmark = pytest.mark.asyncio

LOCAL_OUTPUT = "synthetic-local-only-result"


async def run(
    agent: Agent[Any],
    prompt: str | list[TResponseInputItem] | RunState[Any],
    session: Session,
    streamed: bool,
    config: RunConfig | None = None,
) -> RunResult | RunResultStreaming:
    if not streamed:
        return await Runner.run(agent, prompt, session=session, run_config=config)
    result = Runner.run_streamed(agent, prompt, session=session, run_config=config)
    async for _ in result.stream_events():
        pass
    return result


def without_tools(items: list[TResponseInputItem]) -> list[TResponseInputItem]:
    return [
        item for item in items if item.get("type") not in {"function_call", "function_call_output"}
    ]


def filter_tools(data: CallModelData[Any]) -> ModelInputData:
    return ModelInputData(
        input=without_tools(data.model_data.input), instructions=data.model_data.instructions
    )


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("filter_kind", ["model", "session", "redact"])
async def test_automatic_compaction_retains_hidden_tool_output_until_full_replay(
    streamed: bool, filter_kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    client = MagicMock()
    summary = {"type": "compaction", "id": "cmp-test", "encrypted_content": "synthetic-summary"}
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[summary]))
    session = OpenAIResponsesCompactionSession(
        "visibility", SimpleListSession(), client=client, should_trigger_compaction=lambda _: True
    )
    model = ScriptedModel(
        steps=[
            [get_function_tool_call("lookup")],
            [get_text_message("ok")],
            [get_text_message("done")],
        ]
    )
    agent = Agent(
        name="worker",
        model=model,
        model_settings=ModelSettings(store=False),
        tools=[get_function_tool(name="lookup", return_value=LOCAL_OUTPUT)],
        tool_use_behavior="stop_on_first_tool",
    )
    await run(agent, "first", session, streamed)
    client.responses.compact.assert_not_awaited()

    def session_filter(
        history: list[TResponseInputItem], new_input: list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        return without_tools(history) + new_input

    def redact(data: CallModelData[Any]) -> ModelInputData:
        items = [
            cast(TResponseInputItem, {**item, "output": "redacted"})
            if item.get("type") == "function_call_output"
            else item
            for item in data.model_data.input
        ]
        return ModelInputData(input=items, instructions=data.model_data.instructions)

    config = (
        RunConfig(session_input_callback=session_filter)
        if filter_kind == "session"
        else RunConfig(call_model_input_filter=redact if filter_kind == "redact" else filter_tools)
    )
    await run(agent, "second", session, streamed, config)
    assert LOCAL_OUTPUT not in str(model.calls[1].input)
    client.responses.compact.assert_not_awaited()
    assert LOCAL_OUTPUT in str(await session.get_items())
    assert "Session history was retained" in caplog.text
    assert LOCAL_OUTPUT not in caplog.text

    await run(agent, "third", session, streamed)
    assert LOCAL_OUTPUT in str(model.calls[2].input)
    client.responses.compact.assert_awaited_once()
    assert LOCAL_OUTPUT in str(client.responses.compact.call_args.kwargs["input"])
    assert await session.get_items() == [summary]


@pytest.mark.parametrize("async_store", [False, True], ids=["sqlite", "async-sqlite"])
async def test_manual_auto_compaction_preserves_another_writers_input(
    tmp_path: Path, async_store: bool
) -> None:
    client = MagicMock()
    summary = {"type": "compaction", "id": "cmp-test", "encrypted_content": "summary"}
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[summary]))
    factory = AsyncSQLiteSession if async_store else SQLiteSession
    first = factory("shared", tmp_path / "chat.db")
    second = factory("shared", tmp_path / "chat.db")

    def wrap(store: Session) -> OpenAIResponsesCompactionSession:
        return OpenAIResponsesCompactionSession(
            "shared", store, client=client, should_trigger_compaction=lambda _: False
        )

    session, other = wrap(first), wrap(second)
    note: TResponseInputItem = {"role": "user", "content": "No nuts, please."}

    async def prepare(
        history: list[TResponseInputItem], new: list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        # The async store confirms contiguous appends, so interleave before the first save.
        await other.add_items([note])
        return history + new

    async def reply(_: Any) -> ModelStep:
        if not async_store:
            # Reproduce the write during the model request with native SQLite.
            await other.add_items([note])
        return ModelStep(output=[get_text_message("Booked.")], response_id="resp-first")

    agent = Agent(
        name="worker",
        model=ScriptedModel(
            steps=[
                ModelStep.respond(reply),
                ModelStep(output=[get_text_message("Updated.")], response_id="resp-next"),
            ]
        ),
    )
    try:
        config = RunConfig(session_input_callback=prepare) if async_store else None
        await Runner.run(agent, "Dinner for two.", session=session, run_config=config)
        before = await other.get_items()
        assert before[0 if async_store else 1] == note
        await session.run_compaction({"force": True})
        assert await other.get_items() == before
        client.responses.compact.assert_not_awaited()

        # A policy-driven retry must not cache the partial turn again.
        await session.run_compaction()
        await other.add_items([{"role": "assistant", "content": "Noted."}])

        # A later turn sees the whole conversation and can compact by response ID again.
        await Runner.run(agent, "Confirm.", session=session)
        await session.run_compaction({"force": True})
        client.responses.compact.assert_awaited_once_with(
            model=session.model, previous_response_id="resp-next"
        )
        assert await other.get_items() == [summary]
    finally:
        for store in (first, second):
            if isinstance(store, AsyncSQLiteSession):
                await store.close()
            else:
                store.close()


@contextmanager
def _shared_compaction_sessions(
    tmp_path: Path, client: MagicMock, *, budget: int | None = 2, limit: int | None = None
) -> Iterator[tuple[OpenAIResponsesCompactionSession, OpenAIResponsesCompactionSession]]:
    db = tmp_path / "chat.db"
    with (
        closing(
            SQLiteSession("shared", db, session_settings=SessionSettings(limit=limit))
        ) as first,
        closing(SQLiteSession("shared", db)) as second,
    ):
        yield (
            OpenAIResponsesCompactionSession(
                "shared",
                first,
                client=client,
                should_trigger_compaction=lambda _: False,
                max_rollback_items=budget,
            ),
            OpenAIResponsesCompactionSession("shared", second, client=client),
        )


@pytest.mark.parametrize(
    "removal, budget, limit",
    [
        ("clear", None, None),
        ("pop", None, None),
        ("undo", 2, None),
        ("pop", 2, None),
        ("pop", 2, 0),
    ],
)
async def test_manual_auto_retry_cannot_restore_removed_history(
    tmp_path: Path, removal: str, budget: int | None, limit: int | None
) -> None:
    client = MagicMock()
    client.responses.compact = AsyncMock(
        return_value=SimpleNamespace(output=[{"type": "compaction", "encrypted_content": "old"}])
    )
    model = ScriptedModel(
        steps=[ModelStep(output=[get_text_message("Booked.")], response_id="resp-old")]
    )
    with _shared_compaction_sessions(tmp_path, client, budget=budget, limit=limit) as (
        session,
        other,
    ):
        await Runner.run(Agent(name="worker", model=model), "Dinner for two.", session=session)
        original = await other.get_items()
        assert len(original) == 2
        note: TResponseInputItem = {"role": "user", "content": "Change the booking."}
        await other.add_items([note])
        if budget is None:
            await session.run_compaction({"force": True})
        else:
            with pytest.raises(ValueError, match="exceeds max_rollback_items"):
                await session.run_compaction({"force": True})
        assert await other.get_items() == [*original, note]
        client.responses.compact.assert_not_awaited()

        if removal == "clear":
            await other.clear_session()
            remaining: list[TResponseInputItem] = []
        else:
            assert await other.pop_item() == note
            remaining = original
            if removal == "pop":
                # Removing the old answer leaves a matching prefix.
                assert await other.pop_item() == original[-1]
                remaining = original[:1]
        await session.run_compaction({"force": True})
        client.responses.compact.assert_not_awaited()
        assert await other.get_items() == remaining

        if removal == "undo":
            await session.run_compaction({"force": True, "compaction_mode": "previous_response_id"})
            client.responses.compact.assert_awaited_once_with(
                model=session.model, previous_response_id="resp-old"
            )
        elif budget is not None:
            await session.run_compaction({"force": True, "response_id": "resp-supplied"})
            client.responses.compact.assert_awaited_once_with(
                model=session.model, previous_response_id="resp-supplied"
            )


async def test_manual_auto_retry_after_rollback_overflow_during_request(tmp_path: Path) -> None:
    client = MagicMock()
    note: TResponseInputItem = {"role": "user", "content": "Correction."}

    async def compact(**kwargs: Any) -> SimpleNamespace:
        # Commit the other writer's append after preflight but before rollback refresh.
        await other.add_items([note])
        return SimpleNamespace(output=[])

    client.responses.compact = AsyncMock(side_effect=compact)
    model = ScriptedModel(
        steps=[ModelStep(output=[get_text_message("Done.")], response_id="resp-old")]
    )
    with _shared_compaction_sessions(tmp_path, client) as (session, other):
        await Runner.run(Agent(name="worker", model=model), "Hello.", session=session)
        original = await other.get_items()
        with pytest.raises(ValueError, match="exceeds max_rollback_items"):
            await session.run_compaction({"force": True})
        assert await other.get_items() == [*original, note]
        assert await other.pop_item() == note
        await session.run_compaction({"force": True})
        client.responses.compact.assert_awaited_once_with(
            model=session.model, previous_response_id="resp-old"
        )
        assert await other.get_items() == original


async def test_manual_auto_overflow_preserves_a_covered_exchange(tmp_path: Path) -> None:
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    model = ScriptedModel(
        steps=[ModelStep(output=[get_text_message("Done.")], response_id="resp-covered")]
    )

    def add_context(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(
            input=[{"role": "user", "content": "Model only."}, *data.model_data.input],
            instructions=data.model_data.instructions,
        )

    with _shared_compaction_sessions(tmp_path, client, limit=2) as (session, other):
        await other.add_items([{"role": "user", "content": "Earlier."}])
        await Runner.run(
            Agent(name="worker", model=model),
            "Hello.",
            session=session,
            run_config=RunConfig(call_model_input_filter=add_context),
        )
        history = await other.get_items()
        assert len(history) == 3
        with pytest.raises(ValueError, match="exceeds max_rollback_items"):
            await session.run_compaction({"force": True})
        client.responses.compact.assert_not_awaited()

        # Keep only the last turn, which still fits within the model exchange.
        await other.clear_session()
        await other.add_items(history[-2:])
        await session.run_compaction({"force": True})
        client.responses.compact.assert_awaited_once_with(
            model=session.model, previous_response_id="resp-covered"
        )
        assert await other.get_items() == []


@pytest.mark.parametrize("mode", ["input", "previous_response_id"])
@pytest.mark.parametrize("with_wrapper", [False, True])
async def test_manual_compaction_can_explicitly_replace_filtered_history(
    mode: Literal["input", "previous_response_id"], with_wrapper: bool
) -> None:
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    history: list[TResponseInputItem] = [{"role": "user", "content": LOCAL_OUTPUT}]
    session = OpenAIResponsesCompactionSession(
        "manual",
        SimpleListSession(history=history),
        client=client,
        compaction_mode=mode,
        should_trigger_compaction=lambda _: True,
    )
    model = ScriptedModel(steps=[[get_text_message("ok")]])
    result = await run(
        Agent(name="worker", model=model),
        "visible",
        session,
        False,
        RunConfig(session_input_callback=lambda _history, new: new),
    )
    client.responses.compact.assert_not_awaited()
    assert LOCAL_OUTPUT in str(await session.get_items())
    await session.run_compaction(
        {"force": True}, wrapper=result.context_wrapper if with_wrapper else None
    )
    client.responses.compact.assert_awaited_once()
    if mode == "input":
        assert LOCAL_OUTPUT in str(client.responses.compact.call_args.kwargs["input"])
    assert await session.get_items() == []


@pytest.mark.parametrize("streamed", [False, True])
async def test_automatic_compaction_respects_backend_id_matching_policy(streamed: bool) -> None:
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    backend = IdStrippingSession()
    duplicate: TResponseInputItem = {"role": "user", "content": "repeated request"}
    await backend.add_items([duplicate, duplicate])
    session = OpenAIResponsesCompactionSession(
        "id-stripping",
        backend,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )
    model = ScriptedModel(steps=[[get_text_message("ok")], [get_text_message("done")]])
    agent = Agent(name="worker", model=model)
    await run(
        agent,
        "filtered",
        session,
        streamed,
        RunConfig(session_input_callback=lambda history, new: history[1:] + new),
    )
    client.responses.compact.assert_not_awaited()
    assert (await session.get_items()).count(duplicate) == 2
    assert all("id" not in item for item in await session.get_items())

    await run(agent, "complete", session, streamed)
    client.responses.compact.assert_awaited_once()
    compact_input = client.responses.compact.call_args.kwargs["input"]
    assert compact_input.count(duplicate) == 2
    assert "done" in str(compact_input)
    assert await session.get_items() == []


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("encrypted", [False, True])
@pytest.mark.parametrize("deferred", [False, True])
async def test_automatic_compaction_hook_approves_the_reloaded_snapshot(
    streamed: bool,
    encrypted: bool,
    deferred: bool,
) -> None:
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    backend = SQLiteSession("hook-snapshot", session_settings={"limit": 1})
    approved_views: list[list[TResponseInputItem]] = []

    def approve(context: Any) -> bool:
        items = context["session_items"]
        approved_views.append(list(items))
        return LOCAL_OUTPUT not in str(items)

    compaction = OpenAIResponsesCompactionSession(
        "hook-snapshot",
        backend,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=approve,
    )
    session: SessionABC = compaction
    if encrypted:
        pytest.importorskip("cryptography")
        from agents.extensions.memory.encrypt_session import EncryptedSession

        session = EncryptedSession("hook-snapshot", compaction, encryption_key="synthetic-test-key")
    try:
        await session.add_items(
            [
                {"role": "user", "content": LOCAL_OUTPUT},
                {"role": "user", "content": "visible tail"},
            ]
        )
        model = ScriptedModel(
            steps=([[get_function_tool_call("lookup")]] if deferred else [])
            + [[get_text_message("ok")]]
        )
        await run(
            Agent(
                name="worker",
                model=model,
                tools=[get_function_tool(name="lookup", return_value="tool result")],
            ),
            "full read",
            session,
            streamed,
            RunConfig(session_settings={"limit": 100}),
        )
        assert LOCAL_OUTPUT in str(model.calls[-1].input)
        assert LOCAL_OUTPUT not in str(approved_views[0])
        client.responses.compact.assert_not_awaited()
        assert LOCAL_OUTPUT in str(approved_views[-1])
        assert LOCAL_OUTPUT in str(await session.get_items(limit=100))
        if deferred:
            assert compaction._get_deferred_compaction_response_id() is not None
    finally:
        backend.close()


@pytest.mark.parametrize("streamed", [False, True])
async def test_handoff_filter_cannot_expose_omitted_history_through_compaction(
    streamed: bool,
) -> None:
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "handoff",
        SimpleListSession(),
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )
    target_model = ScriptedModel(steps=[[get_text_message("done")]])
    target = Agent(name="target", model=target_model)

    def omit_history(data: HandoffInputData) -> HandoffInputData:
        return replace(data, input_history=())

    source = Agent(
        name="source",
        model=ScriptedModel(steps=[[get_handoff_tool_call(target)]]),
        handoffs=[handoff(target, input_filter=omit_history)],
    )
    await run(source, LOCAL_OUTPUT, session, streamed)
    assert LOCAL_OUTPUT not in str(target_model.calls[0].input)
    client.responses.compact.assert_not_awaited()
    assert LOCAL_OUTPUT in str(await session.get_items())


async def test_encrypted_session_checks_decrypted_history() -> None:
    pytest.importorskip("cryptography")
    from agents.extensions.memory.encrypt_session import EncryptedSession

    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    backend = SimpleListSession()
    compaction = OpenAIResponsesCompactionSession(
        "encrypted",
        backend,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )
    session = EncryptedSession("encrypted", compaction, encryption_key="synthetic-test-key")
    await session.add_items([{"role": "user", "content": LOCAL_OUTPUT}])
    model = ScriptedModel(steps=[[get_text_message("ok")], [get_text_message("done")]])
    agent = Agent(name="worker", model=model)
    await run(
        agent, "visible", session, True, RunConfig(session_input_callback=lambda _h, new: new)
    )
    client.responses.compact.assert_not_awaited()
    assert LOCAL_OUTPUT in str(await session.get_items())
    assert LOCAL_OUTPUT not in str(await backend.get_items())
    await run(agent, "full replay", session, True)
    client.responses.compact.assert_awaited_once()
    assert LOCAL_OUTPUT in str(client.responses.compact.call_args.kwargs["input"])


@pytest.mark.parametrize("streamed", [False, True])
async def test_resumed_tool_output_stays_local_when_filtered(streamed: bool) -> None:
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "resume",
        SimpleListSession(),
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )
    tool = get_function_tool(name="lookup", return_value=LOCAL_OUTPUT)
    tool.needs_approval = True
    model = ScriptedModel(steps=[[get_function_tool_call("lookup")], [get_text_message("ok")]])
    agent = Agent(name="worker", model=model, tools=[tool], tool_use_behavior="stop_on_first_tool")
    interrupted = await run(agent, "first", session, streamed)
    state = interrupted.to_state()
    state.approve(interrupted.interruptions[0])
    serialized = state.to_json()
    assert "_session_compaction_model_exchange" not in str(serialized)
    restored = await RunState.from_json(agent, serialized)
    resumed = await run(agent, restored, session, streamed)
    assert resumed.final_output == LOCAL_OUTPUT
    await run(agent, "second", session, streamed, RunConfig(call_model_input_filter=filter_tools))
    assert LOCAL_OUTPUT not in str(model.calls[-1].input)
    client.responses.compact.assert_not_awaited()
    assert LOCAL_OUTPUT in str(await session.get_items())


async def _assert_manual_compaction_deferred(
    session: OpenAIResponsesCompactionSession, client: MagicMock, response_id: str | None
) -> None:
    assert response_id is not None
    pending = await session.get_items()
    await session.run_compaction({"force": True, "compaction_mode": "input"})
    await session.run_compaction(
        {"force": True, "compaction_mode": "previous_response_id", "response_id": response_id}
    )
    client.responses.compact.assert_not_awaited()
    assert await session.get_items() == pending


async def test_manual_compaction_preserves_call_first_visible_during_rollback_refresh() -> None:
    prompt: TResponseInputItem = {"role": "user", "content": "lookup"}
    call: TResponseInputItem = {
        "type": "function_call",
        "name": "lookup",
        "arguments": "{}",
        "call_id": "pending",
    }
    backend = SimpleListSession(history=[call, prompt])
    # The policy sees a limited tail and the store returns an older full read
    # until the post-request rollback refresh.
    backend.get_items = AsyncMock(side_effect=[[prompt], [prompt], [call, prompt]])  # type: ignore[method-assign]
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession("refresh", backend, client=client)

    await session.run_compaction({"force": True})

    client.responses.compact.assert_awaited_once_with(model=session.model, input=[prompt])
    assert backend.saved_items == [call, prompt]


async def test_manual_compaction_accepts_external_async_calls_and_filtered_outputs() -> None:
    history: list[TResponseInputItem] = [
        {"type": "function_call_output", "call_id": "filtered", "output": "ok"},
        {"type": "mcp_approval_response", "approval_request_id": "filtered-mcp", "approve": True},
        {
            "type": "function_call",
            "call_id": "job",
            "name": "start",
            "arguments": "{}",
            "async": True,
        },
    ]
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "external", SimpleListSession(history=history), client=client, max_rollback_items=3
    )
    await session.run_compaction({"force": True})
    client.responses.compact.assert_awaited_once_with(model=session.model, input=history)


@pytest.mark.parametrize(("limit", "budget"), [(None, None), (2, None), (2, 4)])
async def test_manual_compaction_waits_for_all_parallel_calls(
    limit: int | None, budget: int | None
) -> None:
    backend = SQLiteSession("parallel", session_settings=SessionSettings(limit=limit))
    client = MagicMock()
    summary = {"type": "compaction", "id": "cmp-test", "encrypted_content": "synthetic-summary"}
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[summary]))
    session = OpenAIResponsesCompactionSession(
        "parallel",
        backend,
        client=client,
        should_trigger_compaction=lambda _: True,
        max_rollback_items=budget,
    )
    history: list[TResponseInputItem] = [
        {"type": "function_call", "name": "lookup", "arguments": "{}", "call_id": "pending"},
        {"type": "function_call", "name": "lookup", "arguments": "{}", "call_id": "done"},
        {"type": "function_call_output", "call_id": "done", "output": "ok"},
    ]
    try:
        await session.add_items(history)
        await session.run_compaction()
        client.responses.compact.assert_not_awaited()
        assert await session.get_items(limit=10) == history

        await session.add_items(
            [{"type": "function_call_output", "call_id": "pending", "output": "ok"}]
        )
        await session.run_compaction({"force": True, "response_id": "resp-complete"})
        client.responses.compact.assert_awaited_once_with(
            model=session.model, previous_response_id="resp-complete"
        )
        assert await session.get_items(limit=10) == [summary]
    finally:
        backend.close()


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("approve", [False, True])
@pytest.mark.parametrize("atomic_backend", [False, True])
async def test_pending_approval_defers_compaction(
    streamed: bool, approve: bool, atomic_backend: bool, caplog: pytest.LogCaptureFixture
) -> None:
    client = MagicMock()
    summary = {"type": "compaction", "id": "cmp-test", "encrypted_content": "synthetic-summary"}
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[summary]))
    backend = SQLiteSession("approval") if atomic_backend else SimpleListSession()
    session = OpenAIResponsesCompactionSession(
        "approval",
        backend,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )
    tool = get_function_tool(name="lookup", return_value=LOCAL_OUTPUT)
    tool.needs_approval = True
    call = get_function_tool_call("lookup")
    model = ScriptedModel(
        steps=[
            [call],
            [get_text_message("resolved")],
            [get_text_message("next")],
            [get_text_message("done")],
        ]
    )
    agent = Agent(name="worker", model=model, tools=[tool])
    try:
        interrupted = await run(agent, "first", session, streamed)
        assert len(interrupted.interruptions) == 1
        client.responses.compact.assert_not_awaited()
        assert any(item.get("call_id") == call.call_id for item in await session.get_items())
        await _assert_manual_compaction_deferred(session, client, interrupted.last_response_id)

        state = await RunState.from_json(agent, interrupted.to_state().to_json())
        if approve:
            state.approve(interrupted.interruptions[0])
        else:
            state.reject(interrupted.interruptions[0])
        await run(agent, state, session, streamed)
        client.responses.compact.assert_not_awaited()
        assert "could not verify session history" in caplog.text
        assert "restoring a saved RunState" in caplog.text

        for items in (model.calls[1].input, await session.get_items()):
            assert [item["type"] for item in items if item.get("call_id") == call.call_id] == [
                "function_call",
                "function_call_output",
            ]

        await run(agent, "second", session, streamed)
        client.responses.compact.assert_awaited_once()
        assert [
            item["type"]
            for item in client.responses.compact.call_args.kwargs["input"]
            if item.get("call_id") == call.call_id
        ] == ["function_call", "function_call_output"]
        assert await session.get_items() == [summary]

        await run(agent, "third", session, streamed)
        assert model.calls[3].input == [summary, {"role": "user", "content": "third"}]
    finally:
        if isinstance(backend, SQLiteSession):
            backend.close()


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("approve", [False, True])
async def test_pending_hosted_mcp_approval_defers_compaction(streamed: bool, approve: bool) -> None:
    client = MagicMock()
    summary = {"type": "compaction", "id": "cmp-mcp", "encrypted_content": "synthetic-summary"}
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[summary]))
    backend = SQLiteSession("mcp-approval")
    session = OpenAIResponsesCompactionSession(
        "mcp-approval",
        backend,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )
    request = McpApprovalRequest(
        id="approval-1",
        type="mcp_approval_request",
        arguments="{}",
        name="lookup",
        server_label="synthetic",
    )
    model = ScriptedModel(
        steps=[
            get_exact_output_stream_step([request]) if streamed else [request],
            [get_text_message("resolved")],
            [get_text_message("next")],
            [get_text_message("done")],
        ]
    )
    agent = Agent(
        name="worker",
        model=model,
        tools=[
            HostedMCPTool(
                tool_config={
                    "type": "mcp",
                    "server_label": "synthetic",
                    "server_url": "https://synthetic.example/mcp",
                    "require_approval": "always",
                }
            )
        ],
    )
    try:
        interrupted = await run(agent, "first", session, streamed)
        assert len(interrupted.interruptions) == 1
        client.responses.compact.assert_not_awaited()
        assert request.model_dump(exclude_unset=True) in await session.get_items()
        await _assert_manual_compaction_deferred(session, client, interrupted.last_response_id)

        state = await RunState.from_json(agent, interrupted.to_state().to_json())
        if approve:
            state.approve(interrupted.interruptions[0])
        else:
            state.reject(interrupted.interruptions[0])
        await run(agent, state, session, streamed)
        for items in (model.calls[1].input, await session.get_items()):
            assert request.model_dump(exclude_unset=True) in items
            responses = [item for item in items if item.get("type") == "mcp_approval_response"]
            assert len(responses) == 1
            assert responses[0]["approval_request_id"] == request.id
            assert responses[0]["approve"] is approve

        await run(agent, "second", session, streamed)
        client.responses.compact.assert_awaited_once()
        compact_input = client.responses.compact.call_args.kwargs["input"]
        assert request.model_dump(exclude_unset=True) in compact_input
        assert any(
            item.get("type") == "mcp_approval_response"
            and item.get("approval_request_id") == request.id
            and item.get("approve") is approve
            for item in compact_input
        )
        assert await session.get_items() == [summary]

        await run(agent, "third", session, streamed)
        assert model.calls[3].input == [summary, {"role": "user", "content": "third"}]
    finally:
        backend.close()


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("encrypted", [False, True])
async def test_backend_read_limit_cannot_hide_retained_history_from_compaction(
    streamed: bool, encrypted: bool
) -> None:
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    backend = SQLiteSession("limited", session_settings={"limit": 1})
    session: SessionABC = OpenAIResponsesCompactionSession(
        "limited",
        backend,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )
    if encrypted:
        pytest.importorskip("cryptography")
        from agents.extensions.memory.encrypt_session import EncryptedSession

        session = EncryptedSession("limited", session, encryption_key="synthetic-test-key")
    try:
        await session.add_items(
            [
                {"role": "user", "content": LOCAL_OUTPUT},
                {"role": "user", "content": "visible tail"},
            ]
        )
        model = ScriptedModel(steps=[[get_text_message("ok")], [get_text_message("done")]])
        agent = Agent(name="worker", model=model)
        await run(agent, "limited read", session, streamed)
        assert LOCAL_OUTPUT not in str(model.calls[0].input)
        client.responses.compact.assert_awaited_once()
        assert LOCAL_OUTPUT not in str(client.responses.compact.call_args.kwargs["input"])
        assert LOCAL_OUTPUT in str(await session.get_items(limit=100))

        await run(
            agent,
            "full read",
            session,
            streamed,
            RunConfig(session_settings={"limit": 100}),
        )
        assert LOCAL_OUTPUT in str(model.calls[1].input)
        assert client.responses.compact.await_count == 2
        assert LOCAL_OUTPUT in str(client.responses.compact.call_args.kwargs["input"])
        assert await session.get_items(limit=100) == []
    finally:
        backend.close()


@pytest.mark.parametrize("approve", [False, True])
@pytest.mark.parametrize("encryption", ["none", "outer", "inner"])
async def test_automatic_compaction_does_not_reload_unbounded_hidden_history(
    approve: bool, encryption: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    backend = SQLiteSession("bounded", session_settings={"limit": 1})
    session: SessionABC = OpenAIResponsesCompactionSession(
        "bounded",
        backend,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: approve,
    )
    clock = [1000]
    if encryption != "none":
        pytest.importorskip("cryptography")
        from agents.extensions.memory.encrypt_session import EncryptedSession

        monkeypatch.setattr("cryptography.fernet.time.time", lambda: clock[0])
        if encryption == "outer":
            session = EncryptedSession(
                "bounded", session, encryption_key="synthetic-test-key", ttl=10
            )
        else:
            session = OpenAIResponsesCompactionSession(
                "bounded",
                EncryptedSession("bounded", backend, encryption_key="synthetic-test-key", ttl=10),
                client=client,
                compaction_mode="input",
                should_trigger_compaction=lambda _: approve,
            )
    try:
        await session.add_items(
            [{"role": "user", "content": f"retained-{index}"} for index in range(100)]
        )
        if encryption != "none":
            clock[0] += 11
            await session.add_items([{"role": "user", "content": "fresh tail"}])
        read = AsyncMock(wraps=backend.get_items)
        backend.get_items = read  # type: ignore[method-assign]
        snapshot_read = AsyncMock(wraps=backend._get_compaction_snapshot)
        backend._get_compaction_snapshot = snapshot_read  # type: ignore[method-assign]
        model = ScriptedModel(steps=[[get_text_message("ok")], [get_text_message("done")]])
        agent = Agent(name="worker", model=model)
        for prompt in ("first", "second"):
            read.reset_mock()
            snapshot_read.reset_mock()
            await run(agent, prompt, session, False)
            # One stored input, one new prompt, one response, and one lookahead item.
            limits = [
                call.kwargs.get("limit", call.args[0] if call.args else None)
                for call in read.call_args_list
            ]
            if approve:
                assert all(call.args[0] <= 4 for call in snapshot_read.call_args_list)
                assert snapshot_read.await_count == 1
            else:
                assert all(limit is None or limit == 1 for limit in limits)
                snapshot_read.assert_not_awaited()
                client.responses.compact.assert_not_awaited()
        assert client.responses.compact.await_count == (2 if approve else 0)
        assert len(await backend.get_items(limit=1000)) == (
            (0 if encryption != "none" else 98)
            if approve
            else (105 if encryption != "none" else 104)
        )
        # Explicit manual compaction can still process the application's approved
        # logical history, including when limited reads omit live history.
        client.responses.compact.reset_mock()
        await session.run_compaction({"force": True})  # type: ignore[attr-defined]
        client.responses.compact.assert_awaited_once()
        if not approve:
            assert "done" in str(client.responses.compact.call_args.kwargs["input"])
        assert await backend.get_items(limit=1000) == []
    finally:
        backend.close()


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("mode", ["input", "previous_response_id"])
async def test_automatic_compaction_preserves_filtered_duplicate_occurrences(
    streamed: bool, mode: Literal["input", "previous_response_id"]
) -> None:
    duplicate: TResponseInputItem = {"role": "user", "content": "repeated request"}
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "duplicates",
        SimpleListSession(history=[duplicate, duplicate]),
        client=client,
        compaction_mode=mode,
        should_trigger_compaction=lambda _: True,
    )
    model = ScriptedModel(steps=[[get_text_message("ok")], [get_text_message("done")]])
    agent = Agent(name="worker", model=model)
    await run(
        agent,
        "filtered",
        session,
        streamed,
        RunConfig(session_input_callback=lambda history, new: history[1:] + new),
    )
    assert model.calls[0].input.count(duplicate) == 1
    client.responses.compact.assert_not_awaited()
    assert (await session.get_items()).count(duplicate) == 2

    await run(agent, "complete", session, streamed)
    assert model.calls[1].input.count(duplicate) == 2
    client.responses.compact.assert_awaited_once()
    if mode == "input":
        assert client.responses.compact.call_args.kwargs["input"].count(duplicate) == 2
    assert await session.get_items() == []


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("mode", ["input", "previous_response_id"])
@pytest.mark.parametrize("filter_kind", ["model", "session"])
async def test_automatic_compaction_preserves_reordered_history(
    streamed: bool, mode: Literal["input", "previous_response_id"], filter_kind: str
) -> None:
    first: TResponseInputItem = {"role": "user", "content": "first stored request"}
    second: TResponseInputItem = {"role": "user", "content": "second stored request"}
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "ordered",
        SimpleListSession(history=[first, second]),
        client=client,
        compaction_mode=mode,
        should_trigger_compaction=lambda _: True,
    )
    model = ScriptedModel(steps=[[get_text_message("ok")], [get_text_message("done")]])
    agent = Agent(name="worker", model=model)

    def reorder(data: CallModelData[Any]) -> ModelInputData:
        items = data.model_data.input
        return ModelInputData(
            input=[items[1], items[0], *items[2:]], instructions=data.model_data.instructions
        )

    config = (
        RunConfig(call_model_input_filter=reorder)
        if filter_kind == "model"
        else RunConfig(session_input_callback=lambda history, new: [*reversed(history), *new])
    )
    await run(agent, "reordered", session, streamed, config)
    assert model.calls[0].input[:2] == [second, first]
    client.responses.compact.assert_not_awaited()
    assert (await session.get_items())[:2] == [first, second]

    model_only: TResponseInputItem = {"role": "user", "content": "model-only context"}

    def add_context(data: CallModelData[Any]) -> ModelInputData:
        items = data.model_data.input
        return ModelInputData(
            input=[items[0], model_only, *items[1:]], instructions=data.model_data.instructions
        )

    await run(agent, "ordered", session, streamed, RunConfig(call_model_input_filter=add_context))
    assert model.calls[1].input[:3] == [first, model_only, second]
    client.responses.compact.assert_awaited_once()
    if mode == "input":
        compact_input = client.responses.compact.call_args.kwargs["input"]
        assert compact_input[:2] == [first, second]
        assert model_only not in compact_input
    assert await session.get_items() == []


@pytest.mark.parametrize("outer", [False, True], ids=["inner", "outer"])
@pytest.mark.parametrize("automatic", [False, True], ids=["manual", "automatic-fallback"])
async def test_whole_history_compaction_retains_unverifiable_encrypted_rows(
    outer: bool, automatic: bool
) -> None:
    pytest.importorskip("cryptography")
    from agents.extensions.memory.encrypt_session import EncryptedSession

    # Exercise automatic whole-history replacement on a backend without atomic suffix support.
    backend = (
        SimpleListSession() if automatic else SQLiteSession("test", session_settings={"limit": 1})
    )
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    original = EncryptedSession("test", backend, "first-synthetic-key")
    history: list[TResponseInputItem] = [{"role": "user", "content": "previous key"}]
    session: SessionABC
    if outer:
        session = EncryptedSession(
            "test",
            OpenAIResponsesCompactionSession(
                "test", backend, client=client, should_trigger_compaction=lambda _: automatic
            ),
            "second-synthetic-key",
        )
    else:
        session = OpenAIResponsesCompactionSession(
            "test",
            EncryptedSession("test", backend, "second-synthetic-key"),
            client=client,
            should_trigger_compaction=lambda _: automatic,
        )
    try:
        await original.add_items(history)
        stored = await backend.get_items()
        if automatic:
            agent = Agent(name="worker", model=ScriptedModel([[get_text_message("reply")]]))
            await Runner.run(agent, "next", session=session)
        else:
            await session.add_items([{"role": "user", "content": "next"}])
            await session.run_compaction({"force": True})
        assert await original.get_items(limit=10) == history
        assert (await backend.get_items(limit=10))[:1] == stored
        assert (await session.get_items(limit=10))[0] == {"role": "user", "content": "next"}
        client.responses.compact.assert_not_awaited()
    finally:
        if isinstance(backend, SQLiteSession):
            backend.close()


async def test_manual_encrypted_compaction_requires_complete_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("cryptography")
    from agents.extensions.memory.encrypt_session import EncryptedSession

    clock = [1000]
    monkeypatch.setattr("cryptography.fernet.time.time", lambda: clock[0])
    backend = SQLiteSession("bounded", session_settings={"limit": 1})
    client = MagicMock()
    summary = {"type": "compaction", "id": "cmp", "encrypted_content": "summary"}
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[summary]))
    decide = MagicMock(side_effect=[False, True, True])
    compact = OpenAIResponsesCompactionSession(
        "bounded", backend, client=client, should_trigger_compaction=decide
    )
    session = EncryptedSession(
        "bounded",
        compact,
        "synthetic-key",
        ttl=10,
        max_scan_items=2,
    )
    session.session_settings = SessionSettings(limit=1)
    try:
        await session.add_items([{"role": "user", "content": "expires"}])
        clock[0] += 11
        latest: TResponseInputItem = {"role": "user", "content": "latest"}
        await session.add_items([latest])
        stored = await backend.get_items(limit=10)
        read = AsyncMock(wraps=backend.get_items)
        monkeypatch.setattr(backend, "get_items", read)

        # A declined policy needs only the configured retrieval window.
        await session.run_compaction()
        read.assert_awaited_once_with(1)
        await session.run_compaction()
        client.responses.compact.assert_not_awaited()
        assert all(call.args[0] <= 2 for call in read.await_args_list)
        assert await backend.get_items(limit=10) == stored

        # A short read proves completeness, and the excluded record has verifiably expired.
        session.max_scan_items = 3
        await session.run_compaction()
        client.responses.compact.assert_awaited_once_with(model=compact.model, input=[latest])
        assert await session.get_items(limit=10) == [summary]
    finally:
        backend.close()


@pytest.mark.parametrize("outer", [False, True], ids=["logical-budget", "raw-budget"])
async def test_manual_encrypted_compaction_respects_rollback_limit(
    outer: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("cryptography")
    from agents.extensions.memory.encrypt_session import EncryptedSession

    clock = [1000]
    monkeypatch.setattr("cryptography.fernet.time.time", lambda: clock[0])
    backend = SQLiteSession("budget")
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    if outer:
        compact = OpenAIResponsesCompactionSession(
            "budget", backend, client=client, max_rollback_items=2
        )
        encrypted = EncryptedSession("budget", compact, "synthetic-key", ttl=10)
    else:
        encrypted = EncryptedSession("budget", backend, "synthetic-key", ttl=10)
        compact = OpenAIResponsesCompactionSession(
            "budget", encrypted, client=client, max_rollback_items=2
        )
    session = encrypted if outer else compact
    try:
        # The inner wrapper can omit expired rows from the logical rollback budget.
        await session.add_items([{"role": "user", "content": "expires"}] * (1 if outer else 2))
        clock[0] += 11
        latest: TResponseInputItem = {"role": "user", "content": "latest"}
        await session.add_items([latest])
        assert await session.get_items() == [latest]
        encrypted.session_settings = SessionSettings(limit=1)
        read = AsyncMock(wraps=backend.get_items)
        monkeypatch.setattr(backend, "get_items", read)
        await session.run_compaction({"force": True})
        client.responses.compact.assert_awaited_once_with(model=compact.model, input=[latest])
        if outer:
            limits = [
                call.args[0] if call.args else call.kwargs["limit"] for call in read.await_args_list
            ]
            assert max(limits) <= 3
        assert await backend.get_items(limit=10) == []
    finally:
        backend.close()


@pytest.mark.parametrize("outer", [False, True])
@pytest.mark.parametrize("failure", ["provider", "policy"])
async def test_manual_compaction_error_keeps_older_history_out_of_traceback(
    outer: bool,
    failure: str,
) -> None:
    pytest.importorskip("cryptography")
    from agents.extensions.memory.encrypt_session import EncryptedSession

    backend = SQLiteSession("limited")
    client = MagicMock()
    client.responses.compact = AsyncMock(side_effect=RuntimeError("provider unavailable"))
    if outer:
        compact = OpenAIResponsesCompactionSession("limited", backend, client=client)
        encrypted = EncryptedSession("limited", compact, "synthetic-key")
    else:
        encrypted = EncryptedSession("limited", backend, "synthetic-key")
        compact = OpenAIResponsesCompactionSession("limited", encrypted, client=client)
    if failure == "policy":
        compact.max_rollback_items = 2
        compact.should_trigger_compaction = MagicMock(
            side_effect=RuntimeError("policy unavailable")
        )
    encrypted.session_settings = SessionSettings(limit=1)
    session = encrypted if outer else compact
    items: list[TResponseInputItem] = [
        {"role": "user", "content": "synthetic-hidden-history"},
        {"role": "user", "content": "latest"},
    ]
    try:
        await session.add_items(items)
        with pytest.raises(RuntimeError, match=f"{failure} unavailable") as exc:
            await session.run_compaction({"force": failure == "provider"})
        if failure == "provider":
            client.responses.compact.assert_awaited_once()
            assert client.responses.compact.call_args.kwargs["input"] == items[-1:]
        else:
            client.responses.compact.assert_not_awaited()
        # Skip this test's own frame, which deliberately retains the original items.
        trace = traceback.TracebackException.from_exception(exc.value, capture_locals=True)
        assert all("synthetic-hidden-history" not in str(frame.locals) for frame in trace.stack[1:])
        assert await session.get_items(limit=10) == items
    finally:
        backend.close()


@pytest.mark.parametrize("outer", [False, True], ids=["inner", "outer"])
@pytest.mark.parametrize("path", ["manual", "limited", "automatic", "snapshot"])
async def test_input_expires_during_compaction(
    outer: bool, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("cryptography")
    from agents.extensions.memory.encrypt_session import EncryptedSession

    clock = [1000]
    monkeypatch.setattr("cryptography.fernet.time.time", lambda: clock[0])
    backend = SQLiteSession("test") if path == "snapshot" else SimpleListSession()
    client = MagicMock()
    expired: TResponseInputItem = {"role": "user", "content": "expires"}
    fresh: TResponseInputItem = {"role": "user", "content": "fresh"}
    summary = {"type": "compaction", "encrypted_content": "summary"}
    original: list[TResponseInputItem] = []

    async def compact(**kwargs: Any) -> SimpleNamespace:
        # Advance the clock after the request has captured the old message.
        original.extend(await backend.get_items())
        clock[0] = 1011
        return SimpleNamespace(
            output=[expired, summary],
            usage=SimpleNamespace(
                input_tokens=7,
                output_tokens=3,
                total_tokens=10,
                input_tokens_details=None,
                output_tokens_details=None,
            ),
        )

    client.responses.compact = AsyncMock(side_effect=compact)
    manual = path in ("manual", "limited")
    mode: Literal["auto", "input"] = "auto" if manual else "input"
    store = backend if outer else EncryptedSession("test", backend, "synthetic-key", ttl=10)
    compaction = OpenAIResponsesCompactionSession(
        "test",
        store,
        client=client,
        compaction_mode=mode,
        should_trigger_compaction=lambda _: True,
    )
    session = EncryptedSession("test", compaction, "synthetic-key", ttl=10) if outer else compaction
    try:
        await session.add_items([expired])
        clock[0] = 1005
        if manual:
            await session.add_items([fresh])
            if path == "limited":
                # An envelope encrypted before a queued append can be stored after a newer one.
                delayed, live = await backend.get_items()
                await backend.clear_session()
                await backend.add_items([live, delayed])
                encrypted = session if outer else store
                encrypted.session_settings = SessionSettings(limit=1)
            wrapper = RunContextWrapper(context=None)
            await session.run_compaction(
                {"force": True, "response_id": "resp_old", "compaction_mode": "input"},
                wrapper=wrapper,
            )
        else:
            agent = Agent(name="worker", model=ScriptedModel([[get_text_message("reply")]]))
            result = await Runner.run(agent, "fresh", session=session)
            assert result.final_output == "reply"
            wrapper = result.context_wrapper

        usage = wrapper.usage

        assert client.responses.compact.call_args.kwargs["input"][0] == expired
        if path == "limited":
            assert client.responses.compact.call_args.kwargs["input"] == [expired]
        assert usage.requests == (1 if manual else 2)
        assert usage.total_tokens == 10
        assert [entry.total_tokens for entry in usage.request_usage_entries] == [10]
        assert await backend.get_items() == original
        surviving = await session.get_items()
        assert surviving[0] == fresh
        assert len(surviving) == (1 if manual else 2)

        client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[summary]))
        await session.run_compaction({"force": True}, wrapper=wrapper)
        client.responses.compact.assert_awaited_once_with(model=compaction.model, input=surviving)
        assert usage.total_tokens == 10
        assert await session.get_items() == [summary]
    finally:
        if isinstance(backend, SQLiteSession):
            backend.close()


async def test_automatic_input_expires_during_compaction_beyond_policy_window() -> None:
    # The policy sees one item, but the model and the compaction request see the full history.
    class LimitedSession(SimpleListSession):
        async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
            return await super().get_items(limit=1 if limit is None else limit)

    expired: TResponseInputItem = {"role": "user", "content": "expires"}
    backend = LimitedSession(history=[expired])
    client = MagicMock()

    async def compact(**kwargs: Any) -> SimpleNamespace:
        assert kwargs["input"][0] == expired
        backend.saved_items.pop(0)
        return SimpleNamespace(output=[expired])

    client.responses.compact = AsyncMock(side_effect=compact)
    session = OpenAIResponsesCompactionSession(
        "test",
        backend,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )
    agent = Agent(name="worker", model=ScriptedModel([[get_text_message("reply")]]))
    await Runner.run(
        agent, "fresh", session=session, run_config=RunConfig(session_settings={"limit": 10})
    )
    client.responses.compact.assert_awaited_once()
    surviving = await session.get_items(limit=10)
    assert len(surviving) == 2
    assert surviving[0].get("content") == "fresh"

    # A short read might also be a lagging replica. Keep the confirmed tail across retries.
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    with patch.object(backend, "get_items", return_value=[expired]):
        await session.run_compaction({"force": True})
    client.responses.compact.assert_not_awaited()
    assert await session.get_items(limit=10) == surviving
    await session.run_compaction({"force": True})
    client.responses.compact.assert_awaited_once_with(model=session.model, input=surviving[-1:])
    assert await session.get_items(limit=10) == []


async def test_only_unselected_prefix_expires_during_compaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("cryptography")
    from agents.extensions.memory.encrypt_session import EncryptedSession

    clock = [1000]
    monkeypatch.setattr("cryptography.fernet.time.time", lambda: clock[0])
    backend = SQLiteSession("test")
    client = MagicMock()
    summary = {"type": "compaction", "encrypted_content": "summary"}

    async def compact(**kwargs: Any) -> SimpleNamespace:
        clock[0] = 1011
        return SimpleNamespace(output=[summary])

    client.responses.compact = AsyncMock(side_effect=compact)
    session = OpenAIResponsesCompactionSession(
        "test",
        EncryptedSession("test", backend, "synthetic-key", ttl=10),
        client=client,
        should_trigger_compaction=lambda _: True,
    )
    try:
        await session.add_items([{"role": "user", "content": "hidden"}])
        prefix = await backend.get_items()
        clock[0] = 1005
        agent = Agent(name="worker", model=ScriptedModel([[get_text_message("reply")]]))
        await Runner.run(
            agent, "fresh", session=session, run_config=RunConfig(session_settings={"limit": 0})
        )
        assert client.responses.compact.call_args.kwargs["input"][0].get("content") == "fresh"
        assert await session.get_items() == [summary]
        assert (await backend.get_items())[:1] == prefix
    finally:
        backend.close()


@pytest.mark.parametrize("outer", [False, True])
async def test_manual_compaction_refreshes_expired_encrypted_history(
    outer: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("cryptography")
    from agents.extensions.memory.encrypt_session import EncryptedSession

    clock = [1000]
    monkeypatch.setattr("cryptography.fernet.time.time", lambda: clock[0])
    backend = SQLiteSession("manual-expiry")
    client = MagicMock()
    # Echo the request so stale input would also be written back with a fresh TTL.
    client.responses.compact = AsyncMock(
        side_effect=lambda **kwargs: SimpleNamespace(output=kwargs["input"])
    )
    session: SessionABC
    if outer:
        session = EncryptedSession(
            "manual-expiry",
            OpenAIResponsesCompactionSession(
                "manual-expiry",
                backend,
                client=client,
                compaction_mode="input",
                should_trigger_compaction=lambda _: False,
            ),
            encryption_key="synthetic-test-key",
            ttl=10,
        )
    else:
        session = OpenAIResponsesCompactionSession(
            "manual-expiry",
            EncryptedSession("manual-expiry", backend, encryption_key="synthetic-test-key", ttl=10),
            client=client,
            compaction_mode="input",
            should_trigger_compaction=lambda _: False,
        )
    try:
        await session.add_items([{"role": "assistant", "content": "synthetic expired item"}])
        await session.run_compaction()  # A declined policy check can populate the cache.
        client.responses.compact.assert_not_awaited()

        clock[0] += 11
        assert await session.get_items() == []
        await session.run_compaction({"force": True})
        client.responses.compact.assert_awaited_once_with(model="gpt-6-luna", input=[])
        assert await session.get_items() == []

        live: TResponseInputItem = {"role": "user", "content": "synthetic live item"}
        await session.add_items([live])
        await session.run_compaction({"force": True})
        assert client.responses.compact.call_args.kwargs["input"] == [live]
        assert await session.get_items() == [live]

        # The item is still valid at the TTL boundary, but may expire during verification.
        clock[0] += 10
        assert await session.get_items() == [live]
        read = backend.get_items

        async def expire_during_verification(limit: int | None = None) -> list[TResponseInputItem]:
            rows = await read(limit)
            if limit is not None:
                clock[0] += 1
            return rows

        client.responses.compact.reset_mock()
        monkeypatch.setattr(backend, "get_items", expire_during_verification)
        await session.run_compaction({"force": True})
        client.responses.compact.assert_not_awaited()
        assert await session.get_items() == []
    finally:
        backend.close()


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("outer", [False, True])
@pytest.mark.parametrize("limited_default", [False, True])
async def test_automatic_compaction_recovers_after_encrypted_history_expires(
    streamed: bool, outer: bool, limited_default: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("cryptography")
    from agents.extensions.memory.encrypt_session import EncryptedSession

    clock = [1000]
    monkeypatch.setattr("cryptography.fernet.time.time", lambda: clock[0])
    backend = SQLiteSession("expiry", session_settings={"limit": 20} if limited_default else None)
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session: SessionABC
    if outer:
        session = EncryptedSession(
            "expiry",
            OpenAIResponsesCompactionSession(
                "expiry", backend, client=client, compaction_mode="input"
            ),
            encryption_key="synthetic-test-key",
            ttl=10,
        )
    else:
        session = OpenAIResponsesCompactionSession(
            "expiry",
            EncryptedSession("expiry", backend, encryption_key="synthetic-test-key", ttl=10),
            client=client,
            compaction_mode="input",
        )
    model = ScriptedModel(steps=[[get_text_message("ok")] for _ in range(15)])
    agent = Agent(name="worker", model=model)
    config = RunConfig(session_settings={"limit": 100}) if limited_default else None
    try:
        await session.add_items([{"role": "user", "content": "expired request"}])
        clock[0] += 11
        for index in range(15):
            await run(agent, f"turn {index}", session, streamed, config)
        client.responses.compact.assert_awaited_once()
        assert len(client.responses.compact.call_args.kwargs["input"]) == 20
        assert "expired request" not in str(client.responses.compact.call_args.kwargs["input"])
        assert len(await backend.get_items(limit=100)) == 10
    finally:
        backend.close()


@pytest.mark.parametrize("outer", [False, True])
async def test_expired_read_overhead_does_not_authorize_hidden_history(
    outer: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("cryptography")
    from agents.extensions.memory.encrypt_session import EncryptedSession

    clock = [1000]
    monkeypatch.setattr("cryptography.fernet.time.time", lambda: clock[0])
    backend = SQLiteSession("expiry-hidden", session_settings={"limit": 1})
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session: SessionABC
    if outer:
        session = EncryptedSession(
            backend.session_id,
            OpenAIResponsesCompactionSession(
                backend.session_id,
                backend,
                client=client,
                compaction_mode="input",
                should_trigger_compaction=lambda _: True,
            ),
            encryption_key="synthetic-test-key",
            ttl=10,
        )
    else:
        session = OpenAIResponsesCompactionSession(
            backend.session_id,
            EncryptedSession(
                backend.session_id, backend, encryption_key="synthetic-test-key", ttl=10
            ),
            client=client,
            compaction_mode="input",
            should_trigger_compaction=lambda _: True,
        )

    def hide_history(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(
            input=[item for item in data.model_data.input if item.get("content") != LOCAL_OUTPUT]
            + [{"role": "user", "content": "model-only context"}],
            instructions=data.model_data.instructions,
        )

    model = ScriptedModel(steps=[[get_text_message("ok")] for _ in range(3)])
    agent = Agent(name="worker", model=model)
    try:
        await session.add_items([{"role": "user", "content": "expired"}] * 10)
        clock[0] += 11
        await session.add_items([{"role": "user", "content": LOCAL_OUTPUT}])
        await run(
            agent,
            "filtered",
            session,
            False,
            RunConfig(session_settings={"limit": 100}, call_model_input_filter=hide_history),
        )
        client.responses.compact.assert_awaited_once()
        assert LOCAL_OUTPUT not in str(model.calls[0].input)
        assert LOCAL_OUTPUT not in str(client.responses.compact.call_args.kwargs["input"])
        assert len(await backend.get_items(limit=100)) == 1
        assert LOCAL_OUTPUT in str(await session.get_items(limit=100))

        read = AsyncMock(wraps=backend.get_items)
        backend.get_items = read  # type: ignore[method-assign]
        await run(agent, "bounded", session, False, RunConfig(call_model_input_filter=hide_history))
        # The previous full read's overhead is not carried into a new bounded turn.
        limits = [
            call.kwargs.get("limit", call.args[0] if call.args else None)
            for call in read.call_args_list
        ]
        assert all(limit is None or limit <= 4 for limit in limits)
        assert client.responses.compact.await_count == 2
        assert LOCAL_OUTPUT not in str(client.responses.compact.call_args.kwargs["input"])
        await run(agent, "visible", session, False, RunConfig(session_settings={"limit": 100}))
        assert client.responses.compact.await_count == 3
        assert LOCAL_OUTPUT in str(client.responses.compact.call_args.kwargs["input"])
        assert await session.get_items(limit=100) == []
    finally:
        backend.close()


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("mode", ["input", "previous_response_id"])
async def test_automatic_compaction_applies_current_reasoning_id_policy(
    streamed: bool, mode: Literal["input", "previous_response_id"]
) -> None:
    backend = SQLiteSession("reasoning-policy")
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        backend.session_id,
        backend,
        client=client,
        compaction_mode=mode,
        should_trigger_compaction=lambda _: False,
    )
    model = ScriptedModel(
        steps=[
            [
                ResponseReasoningItem(id="rs_stored", type="reasoning", summary=[]),
                get_text_message("old"),
            ],
            [get_text_message("done")],
        ]
    )
    agent = Agent(name="worker", model=model)
    try:
        await run(agent, "before policy", session, streamed)
        stored_reasoning = next(
            item for item in await backend.get_items() if item.get("type") == "reasoning"
        )
        assert stored_reasoning.get("id") == "rs_stored"
        decisions: list[list[TResponseInputItem]] = []

        def approve(context: dict[str, Any]) -> bool:
            decisions.append(context["session_items"])
            return True

        session.should_trigger_compaction = approve
        await run(
            agent, "adopt policy", session, streamed, RunConfig(reasoning_item_id_policy="omit")
        )
        sent_reasoning = next(
            item for item in model.calls[1].input if item.get("type") == "reasoning"
        )
        assert "id" not in sent_reasoning
        assert len(decisions) == 2
        approved_reasoning = next(item for item in decisions[-1] if item.get("type") == "reasoning")
        assert approved_reasoning == sent_reasoning
        client.responses.compact.assert_awaited_once()
        if mode == "input":
            compact_reasoning = next(
                item
                for item in client.responses.compact.call_args.kwargs["input"]
                if item.get("type") == "reasoning"
            )
            assert compact_reasoning == sent_reasoning
        assert await backend.get_items() == []
    finally:
        backend.close()


@pytest.mark.parametrize("omit_policy", [False, True])
async def test_reasoning_policy_does_not_authorize_other_input_changes(omit_policy: bool) -> None:
    reasoning: TResponseInputItem = {
        "type": "reasoning",
        "id": "rs_stored",
        "summary": [],
        "encrypted_content": "synthetic-content",
    }
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "reasoning-filter",
        SimpleListSession(history=[reasoning]),
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )

    def change_reasoning(data: CallModelData[Any]) -> ModelInputData:
        items = [dict(item) for item in data.model_data.input]
        if omit_policy:
            items[0]["encrypted_content"] = "different-content"
        else:
            items[0].pop("id")
        return ModelInputData(
            input=cast(list[TResponseInputItem], items), instructions=data.model_data.instructions
        )

    model = ScriptedModel(steps=[[get_text_message("done")]])
    await run(
        Agent(name="worker", model=model),
        "filtered",
        session,
        False,
        RunConfig(
            reasoning_item_id_policy="omit" if omit_policy else None,
            call_model_input_filter=change_reasoning,
        ),
    )
    assert "id" not in model.calls[0].input[0]
    client.responses.compact.assert_not_awaited()
    assert (await session.get_items())[0] == reasoning


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("restore_history_id", [False, True])
async def test_omit_policy_preserves_model_visible_reasoning_ids(
    streamed: bool, restore_history_id: bool
) -> None:
    backend = SQLiteSession("reasoning-caller-input")
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    decisions: list[list[TResponseInputItem]] = []

    def approve(context: dict[str, Any]) -> bool:
        decisions.append(context["session_items"])
        return True

    session = OpenAIResponsesCompactionSession(
        backend.session_id,
        backend,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=approve,
    )

    def restore_id(data: CallModelData[Any]) -> ModelInputData:
        items = [dict(item) for item in data.model_data.input]
        items[0]["id"] = "rs_stored"
        return ModelInputData(
            input=cast(list[TResponseInputItem], items), instructions=data.model_data.instructions
        )

    model = ScriptedModel(steps=[[get_text_message("done")]])
    try:
        await session.add_items([{"type": "reasoning", "id": "rs_stored", "summary": []}])
        await run(
            Agent(name="worker", model=model),
            [
                {"type": "reasoning", "id": "rs_caller", "summary": []},
                {"role": "user", "content": "continue"},
            ],
            session,
            streamed,
            RunConfig(
                reasoning_item_id_policy="omit",
                session_input_callback=lambda history, new: history + new,
                call_model_input_filter=restore_id if restore_history_id else None,
            ),
        )
        sent_reasoning = [item for item in model.calls[0].input if item.get("type") == "reasoning"]
        assert sent_reasoning[0].get("id") == ("rs_stored" if restore_history_id else None)
        assert sent_reasoning[1].get("id") == "rs_caller"
        client.responses.compact.assert_awaited_once()
        compact_reasoning = [
            item
            for item in client.responses.compact.call_args.kwargs["input"]
            if item.get("type") == "reasoning"
        ]
        assert compact_reasoning == sent_reasoning
        assert [item for item in decisions[-1] if item.get("type") == "reasoning"] == sent_reasoning
        assert await backend.get_items() == []
    finally:
        backend.close()
