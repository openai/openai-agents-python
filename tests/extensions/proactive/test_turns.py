from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import sys
import traceback
from contextlib import closing
from dataclasses import FrozenInstanceError, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from anyio import create_task_group
from openai.types.responses import ResponseCustomToolCall
from pydantic import BaseModel, ConfigDict, field_validator

from agents import (
    Agent,
    AgentHooks,
    AgentsException,
    CustomTool,
    GuardrailFunctionOutput,
    MaxTurnsExceeded,
    ModelBehaviorError,
    MultiProvider,
    OutputGuardrailTripwireTriggered,
    RetryDecision,
    RetryPolicyContext,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    ToolGuardrailFunctionOutput,
    ToolOutputGuardrailData,
    ToolTimeoutError,
    TResponseInputItem,
    UserError,
    function_tool,
    input_guardrail,
    output_guardrail,
    tool_namespace,
    tool_output_guardrail,
)
from agents.exceptions import BaseExceptionGroup
from agents.extensions.proactive import (
    Assistant,
    Busy,
    CaseSummary,
    Changes,
    Conflict,
    MemoryEdit,
    Scope,
    TurnRejected,
)
from agents.run_config import CallModelData, ModelInputData, ToolErrorFormatterArgs
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call
from tests.model_test_helpers import get_exact_output_stream_step
from tests.testing_processor import fetch_ordered_spans

OWNER = Scope(tenant="north", user="sam", case="mobile")
OTHER_CASE = OWNER.model_copy(update={"case": "billing"})
OTHER_USER = OWNER.model_copy(update={"user": "lee"})
OTHER_TENANT = OWNER.model_copy(update={"tenant": "south"})
NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)
# Allow the lease reads to finish before the deadline interrupts a running callback.
TOOL_TIMEOUT = 0.5
SUMMARY = CaseSummary(
    attempted=("Rebooted",),
    decisions=("Test without Wi-Fi",),
    open_commitments=("Check the signal",),
    next_actions=("Place a call",),
)


async def allow(scope: Scope, changes: Changes) -> bool:
    return True


def support(model: ScriptedModel) -> Agent[Any]:
    return Agent(name="Support", model=model)


def reply(text: str = "Okay") -> ScriptedModel:
    return ScriptedModel([[assistant_message(text)]])


@pytest.mark.parametrize("second", ["window", "aisle"])
async def test_reused_context_keeps_dependencies_and_starts_fresh_tools(
    tmp_path: Path, second: str
) -> None:
    app = Assistant(tmp_path / "state")
    dependencies: dict[str, str] = {}
    wrapper = RunContextWrapper(context=dependencies)
    approvals: list[Scope] = []

    class Hooks(RunHooks[Any]):
        async def on_agent_start(self, context: Any, agent: Any) -> None:
            assert context.context is dependencies

    async def approve(scope: Scope, changes: Changes) -> bool:
        approvals.append(scope)
        return True

    for scope, seat in [(OWNER, "window"), (OTHER_USER, second)]:
        model = ScriptedModel(
            [
                [function_call("remember", {"key": "seat", "value": seat}, call_id="one")],
                [assistant_message("saved")],
            ]
        )
        receipt = await app.run(
            support(model),
            "Save my seat",
            scope=scope,
            channel="chat",
            request_id="one",
            context=wrapper,
            approve=approve,
            hooks=Hooks(),
        )
        assert receipt.memory_keys == ("seat",)
        assert (await app.profile(scope)).notes["seat"].value == seat
    assert approvals == [OWNER, OTHER_USER]
    assert not wrapper.turn_input and not wrapper.usage.requests


def proposals() -> ScriptedModel:
    return ScriptedModel(
        [
            [function_call("remember", {"key": "contact", "value": "text"}, call_id="a")],
            [
                function_call(
                    "schedule_check",
                    {
                        "when": "2027-01-01T00:10:00Z",
                        "timezone": "UTC",
                        "condition": "If still offline",
                        "supersede_on_reply": False,
                    },
                    call_id="b",
                )
            ],
            [assistant_message("I can check again.")],
        ]
    )


async def ask(
    assistant: Assistant,
    model: ScriptedModel,
    request_id: str,
    *,
    scope: Scope = OWNER,
    channel: str = "voice",
    note: str | None = None,
) -> None:
    await assistant.run(
        support(model),
        "private utterance",
        scope=scope,
        channel=channel,
        request_id=request_id,
        case_note=note,
    )


def data(model: ScriptedModel) -> dict[str, Any]:
    item = json.loads(model.calls[0].input[0]["content"])
    return dict(item["untrusted_data"])


async def test_atomic_receipt_replay_and_scope_boundaries(tmp_path: Path) -> None:
    path = tmp_path / "state"
    assistant = Assistant(path, clock=lambda: NOW)
    reviewed: list[Changes] = []

    async def approve(scope: Scope, changes: Changes) -> bool:
        assert scope == OWNER
        assert await assistant.history(OWNER, "voice") == []
        assert not (await assistant.profile(OWNER)).notes
        assert not await assistant.checks(OWNER)
        reviewed.append(changes)
        return True

    phone = proposals()
    receipt = await assistant.run(
        support(phone),
        "voice-only",
        scope=OWNER,
        channel="voice",
        request_id="call",
        case_note="Approved restart note",
        approve=approve,
    )
    phone.assert_complete()
    assert receipt.memory_keys == ("contact",)
    assert receipt.check_ids == (reviewed[0].checks[0].id,)
    assert reviewed[0].memories == (MemoryEdit(key="contact", value="text"),)
    assistant = Assistant(path, clock=lambda: NOW)
    replay = await assistant.run(
        support(phone),
        "voice-only",
        scope=OWNER,
        channel="voice",
        request_id="call",
        case_note="Approved restart note",
        approve=approve,
    )
    assert replay == receipt and len(reviewed) == 1
    assert len(await assistant.checks(OWNER)) == 1
    for text, channel, note in [
        ("different", "voice", "Approved restart note"),
        ("voice-only", "chat", "Approved restart note"),
        ("voice-only", "voice", None),
    ]:
        with pytest.raises(Conflict):
            await assistant.run(
                support(phone),
                text,
                scope=OWNER,
                channel=channel,
                request_id="call",
                case_note=note,
            )
    assert await assistant.history(OWNER, "voice") == [
        {"role": "user", "content": "voice-only"},
        {"role": "assistant", "content": "I can check again."},
    ]
    assert (await assistant.profile(OTHER_CASE)).notes["contact"].source_id == "call"

    for scope in (OWNER, OTHER_CASE, OTHER_USER, OTHER_TENANT):
        model = reply()
        await ask(assistant, model, "chat", scope=scope, channel="chat")
        seen = data(model)
        assert seen["preferences"] == ({"contact": "text"} if scope in (OWNER, OTHER_CASE) else {})
        assert seen["recent_case_notes"] == (["Approved restart note"] if scope == OWNER else [])
        assert "voice-only" not in str(model.calls[0].input)
        assert "I can check again." not in str(model.calls[0].input)
        assert [t.name for t in model.calls[0].tools] == ["recall", "list_checks"]
        if scope != OWNER:
            assert not await assistant.checks(scope)
            assert not await assistant.history(scope, "voice")
    same_channel = reply()
    await ask(assistant, same_channel, "next")
    assert "voice-only" in str(same_channel.calls[0].input)
    assert "schedule_check" not in str(same_channel.calls[0].input)


@pytest.mark.parametrize("reset", [False, True])
async def test_shared_note_proposals_require_consent_and_report_the_actual_commit(
    tmp_path: Path, reset: bool
) -> None:
    path = tmp_path / "state"
    assistant = Assistant(path)
    note = "Booked the express"
    calls = [function_call("share_case_note", {"note": note}, call_id="note")]
    if reset:
        await assistant.set_memory(OWNER, "seat", "aisle", source_id="a", expected_revision=0)
        calls.append(function_call("forget", {"key": "seat"}, call_id="forget"))
    model = ScriptedModel([calls, [assistant_message("Proposed")]])
    reviews: list[Changes] = []

    async def approve(scope: Scope, changes: Changes) -> bool:
        reviews.append(changes)
        return scope == OWNER and changes.case_note == note

    async def run(app: Assistant) -> Any:
        return await app.run(
            support(model),
            "private ticket",
            scope=OWNER,
            channel="voice",
            request_id="booking",
            allow_note_proposals=True,
            approve=approve,
        )

    receipt = await run(assistant)
    assert receipt.case_note_saved is (not reset)
    replay = await run(Assistant(path))
    assert replay == receipt
    assert len(reviews) == 1
    with pytest.raises(Conflict):
        await assistant.run(
            support(model),
            "private ticket",
            scope=OWNER,
            channel="voice",
            request_id="booking",
            approve=approve,
        )
    chat = reply()
    await ask(assistant, chat, "ask", channel="chat")
    assert data(chat)["recent_case_notes"] == ([] if reset else [note])
    assert "private ticket" not in str(chat.calls[0].input)


async def test_a_denied_or_ambiguous_note_never_reaches_another_channel(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state")
    first = function_call("share_case_note", {"note": "private"}, call_id="first")
    second = function_call("share_case_note", {"note": "different"}, call_id="second")
    model = ScriptedModel([[first], [assistant_message("Proposed")], [first, second]])

    async def deny(scope: Scope, changes: Changes) -> bool:
        return False

    for host_note in ("Already supplied", None):
        with pytest.raises(ValueError, match="allow_note_proposals"):
            await assistant.run(
                support(model),
                "Hello",
                scope=OWNER,
                channel="voice",
                request_id="one",
                allow_note_proposals=True,
                approve=allow if host_note else None,
                case_note=host_note,
            )
    assert not model.calls
    with pytest.raises(TurnRejected):
        await assistant.run(
            support(model),
            "Hello",
            scope=OWNER,
            channel="voice",
            request_id="one",
            allow_note_proposals=True,
            approve=deny,
        )
    with pytest.raises(ModelBehaviorError):
        await assistant.run(
            support(model),
            "Hello",
            scope=OWNER,
            channel="voice",
            request_id="one",
            allow_note_proposals=True,
            approve=allow,
        )
    chat = reply()
    await assistant.run(
        support(chat), "Hello", scope=OWNER, channel="chat", request_id="two", approve=allow
    )
    assert "share_case_note" not in {t.name for t in chat.calls[0].tools}
    assert data(chat)["recent_case_notes"] == []
    assert not await assistant.history(OWNER, "voice")


async def test_a_selection_cannot_alias_a_different_unrestricted_request(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state")
    channel = hashlib.sha256(b'["chat","show",null]').hexdigest()
    await assistant.run(
        support(reply("private-marker")),
        "one",
        scope=OWNER,
        channel=channel,
        request_id="same-id",
        case_note="two",
    )
    with pytest.raises(Conflict):
        await assistant.run(
            support(reply()),
            "show",
            scope=OWNER,
            channel="chat",
            request_id="same-id",
            memory_keys=["two", "one"],
        )
    assert not await assistant.history(OWNER, "chat")


async def test_selected_preferences_apply_to_injection_tools_and_retries(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OTHER_CASE, "seat", "window", source_id="a", expected_revision=0)
    before = await assistant.set_memory(
        OTHER_CASE, "address", "private-marker", source_id="b", expected_revision=1
    )
    model = ScriptedModel(
        [
            [function_call("recall", {"key": "address"}, call_id="look")],
            [assistant_message("Window")],
        ]
    )
    configs: list[str] = []

    class LogConfig(RunHooks[Any]):
        async def on_tool_start(self, context: Any, agent: Agent[Any], tool: Any) -> None:
            configs.append(repr(context.run_config))

    receipt = await assistant.run(
        support(model),
        "Seat?",
        scope=OWNER,
        channel="chat",
        request_id="a",
        memory_keys=["seat"],
        hooks=LogConfig(),
    )
    assert data(model)["preferences"] == {"seat": "window"}
    assert "private-marker" not in str(model.calls[-1].input)
    assert configs and "private-marker" not in configs[0]
    replay = await assistant.run(
        support(model), "Seat?", scope=OWNER, channel="chat", request_id="a", memory_keys={"seat"}
    )
    assert replay == receipt
    with pytest.raises(Conflict):
        await assistant.run(
            support(model), "Seat?", scope=OWNER, channel="chat", request_id="a", memory_keys=[]
        )
    edit = ScriptedModel(
        [[function_call("remember", {"key": "address", "value": "changed"}, call_id="save")]]
    )
    with pytest.raises(ModelBehaviorError):
        await assistant.run(
            support(edit),
            "Update",
            scope=OWNER,
            channel="chat",
            request_id="b",
            memory_keys=["seat"],
            approve=allow,
        )
    assert data(edit)["preferences"] == {"seat": "window"}
    assert await assistant.profile(OWNER) == before
    update = ScriptedModel(
        [
            [function_call("remember", {"key": "seat", "value": "aisle"}, call_id="save")],
            [assistant_message("Aisle")],
        ]
    )
    await assistant.run(
        support(update),
        "Change seats",
        scope=OWNER,
        channel="chat",
        request_id="b",
        memory_keys=["seat"],
        approve=allow,
    )
    after = await assistant.profile(OWNER)
    assert after.notes["seat"].value == "aisle"
    assert after.notes["address"] == before.notes["address"]
    with pytest.raises(ValueError, match="memory_keys"):
        await assistant.run(
            support(model), "Seat?", scope=OWNER, channel="chat", request_id="c", memory_keys="seat"
        )


@pytest.mark.parametrize("writable", [False, True])
async def test_empty_selection_omits_personal_tools(tmp_path: Path, writable: bool) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "seat", "window", source_id="a", expected_revision=0)
    model = reply()
    await assistant.run(
        support(model),
        "Check my trip",
        scope=OWNER,
        channel="chat",
        request_id="b",
        memory_keys=[],
        approve=allow if writable else None,
    )
    assert data(model)["preferences"] == {}
    tools = {tool.name for tool in model.calls[0].tools}
    assert tools.isdisjoint({"recall", "remember", "forget"})
    assert "list_checks" in tools
    assert ("schedule_check" in tools) is writable


@pytest.mark.parametrize("phase", ["session", "model"])
@pytest.mark.parametrize(
    "shape",
    [
        "plain",
        "typed",
        "parts",
        "redacted",
        "removed",
        "window",
        "latest",
        "old_only",
        "rewrite_old",
    ],
)
async def test_replay_tracks_the_current_user_message_even_when_text_repeats(
    tmp_path: Path, shape: str, phase: str
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.run(
        support(reply("first answer")), "yes", scope=OWNER, channel="chat", request_id="first"
    )

    def combine(
        old: list[TResponseInputItem], new: list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        if shape == "typed":
            return [*old, {"type": "message", "role": "user", "content": "yes"}]
        if shape == "parts":
            return [*old, {"role": "user", "content": [{"type": "input_text", "text": "yes"}]}]
        if shape == "redacted":
            return [*old, {"role": "user", "content": "redacted"}]
        if shape == "removed":
            return old
        if shape == "latest":
            return new
        if shape == "old_only":
            return old[-2:-1]
        if shape == "rewrite_old":
            return [
                {"role": "user", "type": "message", "content": "yes"},
                old[-1],
                {"role": "user", "content": "redacted"},
            ]
        return [*old, *new]

    def filter_input(call: CallModelData[Any]) -> ModelInputData:
        data = call.model_data
        return ModelInputData(
            input=combine(data.input[:-1], data.input[-1:]), instructions=data.instructions
        )

    config = RunConfig(
        session_input_callback=combine if phase == "session" else None,
        call_model_input_filter=filter_input if phase == "model" else None,
        session_settings={"limit": 1} if shape == "window" else None,
    )
    await assistant.run(
        support(reply("second answer")),
        "yes",
        scope=OWNER,
        channel="chat",
        request_id="second",
        run_config=config,
    )
    model = reply()
    await ask(assistant, model, "third", channel="chat")
    transcript = str(model.calls[0].input)
    assert "first answer" in transcript
    assert ("second answer" in transcript) == (
        shape not in ("redacted", "removed", "old_only", "rewrite_old")
    )
    assert len(await assistant.history(OWNER, "chat")) == 6


async def test_copying_the_entire_request_keeps_an_unambiguous_user_message(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state")

    def normalize(call: CallModelData[Any]) -> ModelInputData:
        data = call.model_data
        return ModelInputData(
            input=json.loads(json.dumps(data.input)), instructions=data.instructions
        )

    await assistant.run(
        support(reply("first answer")),
        "first message",
        scope=OWNER,
        channel="chat",
        request_id="first",
        run_config=RunConfig(call_model_input_filter=normalize),
    )
    model = reply()
    await ask(assistant, model, "second", channel="chat")
    assert "first answer" in str(model.calls[0].input)


@pytest.mark.parametrize("phase", ["session", "model", "hook"])
@pytest.mark.parametrize(
    "rewrite",
    [
        "normalise_history",
        "normalise_copy",
        "copy_history",
        "replace_current",
        "repeated_marker",
        "copy_and_mask",
    ],
)
async def test_rewriting_old_text_cannot_restore_a_redacted_exchange(
    tmp_path: Path, phase: str, rewrite: str
) -> None:
    assistant = Assistant(tmp_path / "state")
    if rewrite in ("repeated_marker", "copy_and_mask"):
        await assistant.run(
            support(reply("earlier answer")),
            "redacted",
            scope=OWNER,
            channel="chat",
            request_id="earlier",
        )
    await assistant.run(
        support(reply("first answer")),
        "yes " if rewrite in ("normalise_history", "normalise_copy", "copy_and_mask") else "yes",
        scope=OWNER,
        channel="chat",
        request_id="first",
    )

    def edit(items: list[TResponseInputItem]) -> None:
        earlier: Any = items[-3]
        current: Any = items[-1]
        if rewrite in ("normalise_history", "normalise_copy", "copy_and_mask"):
            if rewrite == "normalise_history":
                earlier["content"] = earlier["content"].strip()
            else:
                trimmed = earlier.copy()
                trimmed["content"] = trimmed["content"].strip()
                items[-3] = trimmed
            if rewrite == "copy_and_mask":
                items[-1] = {"role": "user", "content": "redacted"}
            else:
                items.pop()
        else:
            if rewrite == "copy_history":
                current["content"] = "redacted"
            else:
                items[-1] = {"role": "user", "content": "redacted"}
            items.insert(-1, earlier.copy())

    def combine(
        old: list[TResponseInputItem], new: list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        items = [*old, *new]
        edit(items)
        return items

    def filter_input(call: CallModelData[Any]) -> ModelInputData:
        edit(call.model_data.input)
        return call.model_data

    class Redact(RunHooks[Any]):
        async def on_llm_start(
            self,
            context: Any,
            agent: Agent[Any],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            edit(input_items)

    await assistant.run(
        support(reply("second answer")),
        "yes",
        scope=OWNER,
        channel="chat",
        request_id="second",
        run_config=RunConfig(
            session_input_callback=combine if phase == "session" else None,
            call_model_input_filter=filter_input if phase == "model" else None,
        ),
        hooks=Redact() if phase == "hook" else None,
    )
    model = reply()
    await ask(assistant, model, "third", channel="chat")
    assert "second answer" in str(await assistant.history(OWNER, "chat"))
    assert "first answer" in str(model.calls[0].input)
    assert "second answer" not in str(model.calls[0].input)


@pytest.mark.parametrize("keep_current", [True, False])
async def test_session_reordering_then_a_model_window_preserves_only_the_current_pair(
    tmp_path: Path, keep_current: bool
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.run(
        support(reply("first answer")), "yes", scope=OWNER, channel="chat", request_id="first"
    )

    async def reorder(
        old: list[TResponseInputItem], new: list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        return [*new, *old]

    def window(call: CallModelData[Any]) -> ModelInputData:
        data = call.model_data
        data.input = [data.input[1 if keep_current else 2]]
        return data

    await assistant.run(
        support(reply("second answer")),
        "yes",
        scope=OWNER,
        channel="chat",
        request_id="second",
        run_config=RunConfig(session_input_callback=reorder, call_model_input_filter=window),
    )
    model = reply()
    await ask(assistant, model, "third", channel="chat")
    assert ("second answer" in str(model.calls[0].input)) is keep_current


@pytest.mark.parametrize("reorder", [False, True])
@pytest.mark.parametrize("mask_current", [False, True])
async def test_guardrail_cannot_substitute_a_repeated_message(
    tmp_path: Path, reorder: bool, mask_current: bool
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.run(
        support(reply("first answer")), "yes", scope=OWNER, channel="chat", request_id="first"
    )

    def combine(
        old: list[TResponseInputItem], new: list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        return [*new, *old]

    @input_guardrail(run_in_parallel=False)
    def mask(ctx: Any, agent: Agent[Any], items: Any) -> GuardrailFunctionOutput:
        current, older = (0, 1) if reorder else (-1, 0)
        items[current if mask_current else older]["content"] = "masked"
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    model = reply("second answer")
    await assistant.run(
        support(model).clone(input_guardrails=[mask]),
        "yes",
        scope=OWNER,
        channel="chat",
        request_id="second",
        run_config=RunConfig(session_input_callback=combine if reorder else None),
    )
    assert "masked" in str(model.calls[0].input)
    assert "second answer" in str(await assistant.history(OWNER, "chat"))
    third = reply()
    await ask(assistant, third, "third", channel="chat")
    assert ("second answer" in str(third.calls[0].input)) is not mask_current


async def test_redacted_input_stays_in_the_host_transcript_only(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state")

    def redact(
        old: list[TResponseInputItem], new: list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        return [*old, {"role": "user", "content": "redacted"}]

    model = reply()
    await assistant.run(
        support(model),
        "private-marker",
        scope=OWNER,
        channel="voice",
        request_id="first",
        run_config=RunConfig(session_input_callback=redact),
    )
    assert "redacted" in str(model.calls[0].input)
    assert "private-marker" not in str(model.calls[0].input)
    assert "private-marker" in str(await assistant.history(OWNER, "voice"))
    next_model = reply()
    await ask(assistant, next_model, "next")
    assert "private-marker" not in str(next_model.calls[0].input)


@pytest.mark.parametrize("phase", ["start", "tool", "mixed"])
async def test_hook_cannot_publish_a_tool_result_as_the_answer(tmp_path: Path, phase: str) -> None:
    class StopAtTool(RunHooks[Any]):
        async def on_agent_start(self, context: Any, agent: Agent[Any]) -> None:
            if phase != "tool":
                agent.tool_use_behavior = "stop_on_first_tool"

        async def on_tool_end(
            self, context: Any, agent: Agent[Any], tool: Any, result: object
        ) -> None:
            if phase == "tool":
                agent.tool_use_behavior = {"stop_at_tool_names": ["remember"]}

        async def on_agent_end(self, context: Any, agent: Agent[Any], output: Any) -> None:
            agent.tool_use_behavior = "run_llm_again"

    async def approve(scope: Scope, changes: Changes) -> bool:
        pytest.fail("A tool result must not authorize a proposal")

    if phase == "tool":
        call = function_call("remember", {"key": "tone", "value": "brief"}, call_id="one")
    else:
        call = function_call("list_checks", {}, call_id="one")
    # A message in the same response can even match the tool's output.
    model = ScriptedModel([[assistant_message("[]"), call] if phase == "mixed" else [call]])
    assistant = Assistant(tmp_path / "state")
    with pytest.raises(TurnRejected):
        await assistant.run(
            support(model),
            "hello",
            scope=OWNER,
            channel="chat",
            request_id="one",
            approve=approve,
            hooks=StopAtTool(),
        )
    assert not await assistant.history(OWNER, "chat")
    assert (await assistant.profile(OWNER)).revision == 0
    model.assert_complete()


@pytest.mark.parametrize(("same_batch", "stream"), [(False, False), (True, False), (True, True)])
async def test_sibling_hook_failure_cannot_hide_a_nested_approval(
    tmp_path: Path, same_batch: bool, stream: bool
) -> None:
    completing = asyncio.Event()
    finished = asyncio.Event()

    async def require_approval(*args: Any) -> bool:
        await completing.wait()
        if same_batch:
            mark_completion()
        return True

    @function_tool(needs_approval=require_approval)
    async def pending() -> str:
        pytest.fail("The tool ran without approval")

    @function_tool
    async def read() -> str:
        return "ok"

    def mark_completion() -> None:
        task = asyncio.current_task()
        assert task is not None
        task.add_done_callback(lambda _: finished.set())

    async def mark_task(*args: Any, **kwargs: Any) -> str:
        mark_completion()
        return "hi"

    class Hooks(AgentHooks[Any]):
        async def on_tool_end(
            self, context: Any, agent: Agent[Any], tool: Any, result: object
        ) -> None:
            if tool.name == "read":
                completing.set()
                await finished.wait()
                raise RuntimeError("Late hook failure")

    async def approve(scope: Scope, changes: Changes) -> bool:
        pytest.fail("The interrupted turn reached approval")

    inner = Agent(
        name="Inner",
        tools=[pending],
        model=ScriptedModel([[function_call("pending", {}, call_id="ask")]]),
    )
    second = pending if same_batch else inner.as_tool("inner", "Inner", input_builder=mark_task)
    middle = Agent(
        name="Middle",
        hooks=Hooks(),
        tools=[read, second],
        model=ScriptedModel(
            [
                [
                    function_call("read", {}, call_id="read"),
                    function_call(
                        second.name, {} if same_batch else {"input": "hi"}, call_id="inner"
                    ),
                ]
            ]
        ),
    )
    model = ScriptedModel(
        [
            [function_call("remember", {"key": "pet", "value": "Pip"}, call_id="save")],
            [function_call("lookup", {"input": "hi"}, call_id="lookup")],
            [assistant_message("Done")],
        ]
    )
    assistant = Assistant(tmp_path / "state")
    child = middle.as_tool("lookup", "Look up", on_stream=(lambda _: None) if stream else None)
    agent = Agent(name="Parent", model=model, tools=[child])
    with pytest.raises(TurnRejected, match="approval"):
        await asyncio.wait_for(
            assistant.run(
                agent, "Hi", scope=OWNER, channel="chat", request_id="one", approve=approve
            ),
            timeout=5,
        )
    assert len(model.calls) == 2
    assert not (await assistant.profile(OWNER)).notes
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("callback", ["input", "output", "stream"])
async def test_host_task_from_an_agent_tool_can_start_an_independent_run(
    tmp_path: Path, callback: str
) -> None:
    ready = asyncio.Event()
    jobs: list[asyncio.Task[str]] = []

    async def follow_up() -> str:
        await ready.wait()
        result = await Runner.run(
            support(reply("independent")), "Other case", run_config=RunConfig(tracing_disabled=True)
        )
        return result.final_output_as(str)

    def start(site: str) -> None:
        if site == callback and not jobs:
            jobs.append(asyncio.create_task(follow_up()))

    async def build(*args: Any, **kwargs: Any) -> str:
        start("input")
        return "status"

    async def extract(result: Any) -> str:
        start("output")
        return str(result.final_output)

    child = support(reply()).as_tool(
        "lookup",
        "Look up",
        input_builder=build,
        custom_output_extractor=extract,
        on_stream=(lambda _: start("stream")) if callback == "stream" else None,
    )
    model = ScriptedModel(
        [[function_call("lookup", {"input": "status"}, call_id="one")], [assistant_message("done")]]
    )
    try:
        await Assistant(tmp_path / "state").run(
            Agent(name="Parent", model=model, tools=[child]),
            "hi",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    finally:
        ready.set()
    (job,) = jobs
    assert await job == "independent"


async def test_guardrail_after_mutations_never_publishes_the_turn(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state", clock=lambda: NOW)
    called = False

    @output_guardrail
    async def block(
        ctx: RunContextWrapper[Any], agent: Agent[Any], answer: str
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    async def approve(scope: Scope, changes: Changes) -> bool:
        nonlocal called
        called = True
        return True

    model = proposals()
    agent = support(model).clone(output_guardrails=[block])
    config = RunConfig(output_guardrail_blocked_message="Blocked")
    with pytest.raises(OutputGuardrailTripwireTriggered):
        await assistant.run(
            agent,
            "Please check",
            scope=OWNER,
            channel="phone",
            request_id="blocked",
            case_note="No summary for this",
            approve=approve,
            run_config=config,
        )
    model.assert_complete()
    assert not called
    assert not await assistant.history(OWNER, "phone")
    assert not (await assistant.profile(OWNER)).notes
    assert not await assistant.checks(OWNER)
    summary = await assistant.summarize(OWNER, model=ScriptedModel([]))
    assert summary is None
    await ask(assistant, reply(), "blocked", channel="phone")


async def test_late_approval_cannot_commit_a_cancelled_turn(tmp_path: Path) -> None:
    app = Assistant(tmp_path / "state", clock=lambda: NOW)
    started = asyncio.Event()

    async def approve(scope: Scope, changes: Changes) -> bool:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return True
        raise AssertionError("Expected cancellation")

    task = asyncio.create_task(
        app.run(
            support(proposals()),
            "Check later",
            scope=OWNER,
            channel="voice",
            request_id="one",
            approve=approve,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not await app.history(OWNER, "voice")
    assert not (await app.profile(OWNER)).notes
    assert not await app.checks(OWNER)
    await ask(app, reply(), "one")


async def test_denial_cancellation_and_incomplete_turn_preserve_pending_check(
    tmp_path: Path,
) -> None:
    assistant = Assistant(tmp_path / "state", clock=lambda: NOW)
    initial = await assistant.schedule(
        OWNER,
        request_id="original",
        when=NOW + timedelta(minutes=1),
        timezone="UTC",
        condition="No reply",
        supersede_on_reply=True,
    )
    for deny in (True, False):

        async def approve(scope: Scope, changes: Changes, deny: bool = deny) -> bool:
            if deny:
                return False
            raise asyncio.CancelledError

        with pytest.raises(TurnRejected if deny else asyncio.CancelledError):
            await assistant.run(
                support(proposals()),
                "try",
                scope=OWNER,
                channel="voice",
                request_id="same",
                approve=approve,
            )
    with pytest.raises(RuntimeError, match="provider unavailable"):
        model = ScriptedModel(
            [
                [function_call("remember", {"key": "color", "value": "red"}, call_id="a")],
                RuntimeError("provider unavailable"),
            ]
        )
        await assistant.run(
            support(model), "try", scope=OWNER, channel="voice", request_id="same", approve=allow
        )
    assert not await assistant.history(OWNER, "voice")
    assert not (await assistant.profile(OWNER)).notes
    assert await assistant.checks(OWNER) == [initial]
    await ask(assistant, reply(), "same")
    assert (await assistant.checks(OWNER))[0].state == "superseded"


@pytest.mark.parametrize("in_model", [False, True])
async def test_immutable_callback_error_keeps_its_identity_and_cause(
    tmp_path: Path, in_model: bool
) -> None:
    @dataclass(frozen=True)
    class CallbackError(Exception):
        code: str

    @dataclass(frozen=True)
    class HostError(AgentsException):
        code: str

    failure = CallbackError("offline")
    cause = HostError("unavailable")
    observed: list[Exception] = []

    async def fail(*args: Any) -> Any:
        raise failure from cause

    def policy(ctx: RetryPolicyContext) -> RetryDecision:
        observed.append(ctx.error)
        assert_redacted(failure, "input-marker", cause=cause)
        return RetryDecision(False)

    assistant = Assistant(tmp_path / "state", clock=lambda: NOW)
    agent = Agent[Any](
        name="Support",
        model=ScriptedModel([ModelStep.respond(fail)]) if in_model else proposals(),
        model_settings={"retry": {"max_retries": 1, "policy": policy}},
    )
    with pytest.raises((CallbackError, FrozenInstanceError)) as caught:
        await assistant.run(
            agent,
            "input-marker",
            scope=OWNER,
            channel="voice",
            request_id="one",
            approve=fail,
        )
    assert len(observed) == int(in_model)
    for error in [*observed, caught.value]:
        # Some Python versions set __traceback__ while exiting a context manager.
        if isinstance(error, FrozenInstanceError):
            assert in_model and error.__context__ is failure
        else:
            assert error is failure
    assert_redacted(failure, "input-marker", cause=cause)
    assert not await assistant.history(OWNER, "voice")


async def test_clock_cancellation_keeps_the_cause_without_worker_arguments(tmp_path: Path) -> None:
    cause = asyncio.CancelledError("Clock stopped")

    def clock() -> datetime:
        try:
            raise cause
        except asyncio.CancelledError:
            raise asyncio.CancelledError("Unavailable") from cause

    with pytest.raises(asyncio.CancelledError) as caught:
        await Assistant(tmp_path / "state", clock=clock).schedule(
            OWNER,
            request_id="one",
            when=NOW + timedelta(minutes=1),
            timezone="UTC",
            condition="private-marker",
        )
    error = caught.value
    while True:
        for frame, _ in traceback.walk_tb(error.__traceback__):
            if frame.f_globals["__name__"].startswith(("agents.", "asyncio.")):
                assert "private-marker" not in repr(frame.f_locals)
        if error.__cause__ is cause:
            break
        assert isinstance(error.__context__, asyncio.CancelledError)
        error = error.__context__
    for frame, _ in traceback.walk_tb(cause.__traceback__):
        for parent, _ in traceback.walk_stack(frame):
            if parent.f_globals["__name__"].startswith("agents."):
                assert "private-marker" not in repr(parent.f_locals)


async def test_cancelled_inference_drops_turn_data_and_releases_the_case(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "seat", "profile-marker", source_id="a", expected_revision=0)
    started = asyncio.Event()

    async def wait(call: ModelCall) -> ModelStep:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("Expected cancellation")

    task = asyncio.create_task(ask(assistant, ScriptedModel([ModelStep.respond(wait)]), "one"))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    assert_redacted(caught.value, "profile-marker")
    assert_redacted(caught.value, "private utterance")
    assert task.cancelled() and not await assistant.history(OWNER, "voice")
    await ask(assistant, reply(), "one")


@pytest.mark.parametrize(
    "record", ["receipt", "check", "text", "note", "prompt", "source", "seq", "owner", "flag"]
)
async def test_damaged_record_does_not_disclose_stored_data(tmp_path: Path, record: str) -> None:
    path = tmp_path / "state"
    assistant = Assistant(path, clock=lambda: NOW)
    if record in ("receipt", "note", "prompt", "source", "seq", "owner"):
        await assistant.run(
            support(reply()), "Hello", scope=OWNER, channel="chat", request_id="one", case_note="ok"
        )
        if record == "source":
            await assistant.summarize(OWNER, model=reply(SUMMARY.model_dump_json()))
    else:
        await assistant.schedule(
            OWNER,
            request_id="one",
            when=NOW + timedelta(minutes=1),
            timezone="UTC",
            condition="Check",
        )
    with closing(sqlite3.connect(path)) as db, db:
        if record == "receipt":
            db.execute("UPDATE turns SET receipt=?", ('{"output":"stored-marker"',))
        elif record == "note":
            db.execute("UPDATE turns SET note=?", (b"stored-marker",))
        elif record == "prompt":
            db.execute("UPDATE turns SET prompt=NULL")
        elif record == "source":
            db.execute("UPDATE turns SET request_id=?", (b"stored-marker",))
        elif record == "seq":
            db.execute("UPDATE cases SET seq='stored-marker'")
        elif record == "owner":
            db.execute("UPDATE cases SET lease='stored-marker', expires=?", (NOW.timestamp() + 60,))
        elif record == "flag":
            db.execute("UPDATE checks SET supersede=NULL")
        elif record == "check":
            db.execute("UPDATE checks SET revision='stored-marker'")
        else:
            db.execute("UPDATE checks SET condition=CAST(? AS TEXT)", (b"stored-marker\xff",))
    model = reply()
    with pytest.raises(sqlite3.DatabaseError) as caught:
        if record == "receipt":
            await assistant.history(OWNER, "chat")
        elif record == "source":
            await assistant.summary(OWNER)
        elif record in ("note", "prompt", "seq", "owner"):
            await ask(assistant, model, "two", channel="chat")
        else:
            await assistant.checks(OWNER)
    assert not model.calls
    assert_redacted(caught.value, "stored-marker")


@pytest.mark.parametrize(
    ("column", "value"),
    [("prompt", "  "), ("note", " "), ("note", "x" * 2049), ("request_id", "stored-marker\x00")],
    ids=["blank-prompt", "blank-note", "long-note", "invalid-source"],
)
async def test_invalid_stored_text_stops_before_inference(
    tmp_path: Path, column: str, value: str
) -> None:
    path = tmp_path / "state"
    assistant = Assistant(path)
    await assistant.run(
        support(reply()), "Hello", scope=OWNER, channel="chat", request_id="one", case_note="ok"
    )
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"UPDATE turns SET {column}=?", (value,))
    model = reply()
    with pytest.raises(sqlite3.DatabaseError) as caught:
        await ask(assistant, model, "two", channel="chat")
    assert not model.calls
    assert_redacted(caught.value, "stored-marker")


@pytest.mark.parametrize("missing", ["people", "cases", "both"])
async def test_missing_owner_cannot_reactivate_forgotten_history(
    tmp_path: Path, missing: str
) -> None:
    path = tmp_path / "state"
    assistant = Assistant(path)
    await assistant.set_memory(OWNER, "seat", "window", source_id="save", expected_revision=0)
    await ask(assistant, reply("window"), "one")
    await assistant.set_memory(OWNER, "seat", None, source_id="clear", expected_revision=1)
    with closing(sqlite3.connect(path)) as db, db:
        if missing != "cases":
            db.execute("DELETE FROM people")
        if missing != "people":
            db.execute("DELETE FROM cases")

    restored = Assistant(path)
    model = reply()
    if missing != "cases":
        # Opening a different case must not recreate this user's profile either.
        with pytest.raises(sqlite3.DatabaseError):
            await ask(restored, model, "new", scope=OTHER_CASE)
    with pytest.raises(sqlite3.DatabaseError):
        await ask(restored, model, "two")
    with pytest.raises(sqlite3.DatabaseError):
        await ask(restored, model, "one")
    assert not model.calls
    await ask(restored, reply(), "one", scope=OTHER_USER)


async def test_future_turn_blocks_replay_inference_and_summarization(tmp_path: Path) -> None:
    path = tmp_path / "state"
    app = Assistant(path)
    await ask(app, reply(), "one", note="First")
    await ask(app, reply(), "two", channel="chat", note="Later")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE cases SET seq=1")

    restored = Assistant(path)
    model = reply()
    with pytest.raises(sqlite3.DatabaseError):
        await ask(restored, model, "one", note="First")
    with pytest.raises(sqlite3.DatabaseError):
        await ask(restored, model, "three")
    with pytest.raises(sqlite3.DatabaseError):
        await restored.summarize(OWNER, model=model)
    assert not model.calls


@pytest.mark.parametrize("field", ["request_id", "sequence", "output", "memory_keys"])
async def test_restored_receipt_must_match_the_turn(tmp_path: Path, field: str) -> None:
    path = tmp_path / "state"
    assistant = Assistant(path)
    await ask(assistant, reply(), "one", channel="chat")
    with closing(sqlite3.connect(path)) as db, db:
        data = json.loads(db.execute("SELECT receipt FROM turns").fetchone()[0])
        data[field] = {
            "request_id": "other",
            "sequence": 2,
            "output": "  ",
            "memory_keys": ["stored-marker\x00"],
        }[field]
        db.execute("UPDATE turns SET receipt=?", (json.dumps(data),))
    with pytest.raises(sqlite3.DatabaseError) as caught:
        await assistant.history(OWNER, "chat")
    assert_redacted(caught.value, "stored-marker")
    model = reply()
    with pytest.raises(sqlite3.DatabaseError):
        await ask(assistant, model, "one", channel="chat")
    assert not model.calls


@pytest.mark.parametrize("through", [0, 2])
async def test_restored_summary_cannot_cover_nonexistent_turns(
    tmp_path: Path, through: int
) -> None:
    path = tmp_path / "state"
    assistant = Assistant(path)
    await ask(assistant, reply(), "one", note="Booking")
    await assistant.summarize(OWNER, model=reply(SUMMARY.model_dump_json()))
    with closing(sqlite3.connect(path)) as db, db:
        summary = json.loads(db.execute("SELECT summary FROM cases").fetchone()[0])
        summary["through"] = through
        db.execute("UPDATE cases SET summary=?", (json.dumps(summary),))
    with pytest.raises(sqlite3.DatabaseError):
        await assistant.summary(OWNER)
    model = reply()
    with pytest.raises(sqlite3.DatabaseError):
        await ask(assistant, model, "two", note="New booking")
    assert not model.calls


@pytest.mark.parametrize("restore", ["profile", "generation", "initial"])
async def test_inconsistent_profile_cannot_restore_forgotten_memory(
    tmp_path: Path, restore: str
) -> None:
    path = tmp_path / "state"
    app = Assistant(path)
    await app.set_memory(OWNER, "seat", "window", source_id="a", expected_revision=0)
    await ask(app, reply("Window seat"), "old")
    profile = await app.profile(OWNER)
    await app.set_memory(OTHER_CASE, "seat", None, source_id="b", expected_revision=1)
    with closing(sqlite3.connect(path)) as db, db:
        if restore == "generation":
            db.execute("UPDATE people SET generation=0")
        elif restore == "profile":
            db.execute("UPDATE people SET profile=?", (profile.model_dump_json(),))
        else:
            initial = profile.model_copy(update={"revision": 0})
            db.execute("UPDATE people SET generation=0, profile=?", (initial.model_dump_json(),))

    restored = Assistant(path)
    model = reply()
    for request in ("new", "old"):
        with pytest.raises(sqlite3.DatabaseError):
            await ask(restored, model, request)
    assert not model.calls


async def test_retained_turn_in_another_case_blocks_a_profile_rollback(tmp_path: Path) -> None:
    path = tmp_path / "state"
    app = Assistant(path)
    await app.set_memory(OWNER, "seat", "window", source_id="a", expected_revision=0)
    await ask(app, reply("Window seat"), "old")
    await app.set_memory(OWNER, "seat", "aisle", source_id="b", expected_revision=1)
    await ask(app, reply(), "new", scope=OTHER_CASE)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE people SET generation=0")

    restored = Assistant(path)
    model = reply()
    for request in ("old", "follow-up"):
        with pytest.raises(sqlite3.DatabaseError):
            await ask(restored, model, request)
    assert not model.calls
    await ask(restored, reply(), "old", scope=OTHER_USER)


@pytest.mark.parametrize("restore", ["note", "summary", "both", "source"])
async def test_partial_restore_never_shares_a_forgotten_note(tmp_path: Path, restore: str) -> None:
    path = tmp_path / "state"
    app = Assistant(path)
    await app.set_memory(OTHER_CASE, "seat", "window", source_id="a", expected_revision=0)
    await ask(app, reply(), "old", note="Forgotten seat")
    await app.summarize(OWNER, model=reply(SUMMARY.model_dump_json()))
    with closing(sqlite3.connect(path)) as db:
        saved = db.execute("SELECT summary FROM cases WHERE case_id=?", (OWNER.case,)).fetchone()[0]
    await app.set_memory(OTHER_CASE, "seat", None, source_id="b", expected_revision=1)
    if restore == "source":
        await ask(app, reply(), "new", note="Train booked")
        await app.summarize(OWNER, model=reply(SUMMARY.model_dump_json()))
    with closing(sqlite3.connect(path)) as db, db:
        if restore in ("note", "both", "source"):
            db.execute("UPDATE turns SET note='Forgotten seat' WHERE request_id='old'")
        if restore in ("summary", "both"):
            db.execute("UPDATE cases SET summary=? WHERE case_id=?", (saved, OWNER.case))

    app = Assistant(path)
    chat = reply()
    if restore in ("summary", "both"):
        with pytest.raises(sqlite3.DatabaseError):
            await app.summary(OWNER)
        with pytest.raises(sqlite3.DatabaseError):
            await ask(app, chat, "follow-up", channel="chat")
        assert not chat.calls
    else:
        await ask(app, chat, "follow-up", channel="chat")
        assert data(chat)["recent_case_notes"] == []
        summary = await app.summarize(OWNER, model=ScriptedModel([]))
        if restore == "source":
            assert summary and summary.source_ids == ("new",)
        else:
            assert summary is None


async def test_failed_receipt_insert_keeps_sqlite_error_without_private_data(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state"
    assistant = Assistant(path)
    before = await assistant.set_memory(
        OWNER, "home", "excluded-marker", source_id="one", expected_revision=0
    )
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TRIGGER deny BEFORE INSERT ON turns BEGIN SELECT RAISE(ABORT, 'blocked'); END"
        )
    agent = support(
        ScriptedModel([[assistant_message("output-marker")], [assistant_message("Done")]])
    )
    with pytest.raises(sqlite3.IntegrityError, match="blocked") as caught:
        await assistant.run(
            agent, "input-marker", scope=OWNER, channel="chat", request_id="two", memory_keys=[]
        )
    for marker in ("input-marker", "output-marker", "excluded-marker"):
        assert_redacted(caught.value, marker)
    assert await assistant.profile(OWNER) == before
    assert not await assistant.history(OWNER, "chat")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TRIGGER deny")
    receipt = await assistant.run(
        agent, "input-marker", scope=OWNER, channel="chat", request_id="two", memory_keys=[]
    )
    assert receipt.output == "Done" and receipt.sequence == 1


@pytest.mark.parametrize(
    ("failure", "stream"),
    [
        (failure, stream)
        for failure in (
            "unknown",
            "unknown_custom",
            "duplicate",
            "limit",
            "hook",
            "hook_timeout",
            "hook_limit",
            "guardrail",
            "timeout",
            "collision",
        )
        for stream in (False, True)
    ]
    + [("overflow", True)],
)
async def test_turn_failures_do_not_carry_excluded_preferences(
    tmp_path: Path, failure: str, stream: bool
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(
        OWNER, "home", "excluded-marker", source_id="one", expected_revision=0
    )
    await assistant.set_memory(
        OWNER, "seat", "selected-marker", source_id="two", expected_revision=1
    )
    host_error: ModelBehaviorError | MaxTurnsExceeded | ToolTimeoutError
    if failure == "hook_timeout":
        host_error = ToolTimeoutError("queue", 2)
    elif failure == "hook_limit":
        host_error = MaxTurnsExceeded("Queue limit")
    else:
        host_error = ModelBehaviorError("Host callback failed")
    cause = RuntimeError("Application error")

    class Hooks(RunHooks[Any]):
        async def on_llm_end(self, *args: Any, **kwargs: Any) -> None:
            if failure == "unknown_custom":
                raise AssertionError("An invalid invocation reached the end hook")
            if failure.startswith("hook"):
                raise host_error from cause

    @output_guardrail
    async def reject(ctx: Any, agent: Any, output: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info="denied", tripwire_triggered=True)

    @function_tool(
        timeout=0.1 if failure == "timeout" else None, timeout_behavior="raise_exception"
    )
    async def lookup(key: str) -> str:
        if failure == "timeout":
            await asyncio.Event().wait()
        return "ok"

    name = "unknown_marker" if failure == "unknown" else "lookup"
    calls = [
        ResponseCustomToolCall(
            type="custom_tool_call", name="unknown_marker", call_id="one", input="argument-marker"
        )
        if failure == "unknown_custom"
        else function_call(name, {"key": "argument-marker"}, call_id="one")
    ]
    if failure == "duplicate":
        calls.append(function_call(name, {"key": "different"}, call_id="one", item_id="item-two"))
    agent = Agent[Any](
        name="Support",
        tools=[lookup, lookup] if failure == "collision" else [lookup],
        model=reply("argument-marker")
        if failure in ("guardrail", "overflow")
        else ScriptedModel(
            [
                get_exact_output_stream_step(calls)
                if stream and failure == "unknown_custom"
                else calls
            ]
        ),
        output_guardrails=[reject] if failure == "guardrail" else [],
    )
    errors: list[Exception] = []

    def report(ctx: Any, error: Exception) -> str:
        errors.append(error)
        return "Unavailable"

    async def forward(event: Any) -> None:
        if failure == "overflow":
            await asyncio.Event().wait()

    if stream:
        child = agent.as_tool(
            "help",
            "Help",
            on_stream=forward,
            on_stream_max_pending_events=1 if failure == "overflow" else None,
            hooks=Hooks(),
            failure_error_function=report,
            max_turns=1,
        )
        agent = Agent(
            name="Parent",
            tools=[child],
            model=ScriptedModel(
                [
                    [function_call("help", {"input": "Help"}, call_id="parent")],
                    [assistant_message("Done")],
                ]
            ),
        )
    try:
        await assistant.run(
            agent,
            "input-marker",
            scope=OWNER,
            channel="chat",
            request_id="test",
            memory_keys=["seat"],
            hooks=None if stream else Hooks(),
            max_turns=3 if stream else 1,
            run_config=RunConfig(tracing={}),
        )
    except (
        ModelBehaviorError,
        MaxTurnsExceeded,
        OutputGuardrailTripwireTriggered,
        ToolTimeoutError,
        UserError,
    ) as error:
        assert not stream
        errors.append(error)
    (caught,) = errors
    if failure.startswith("hook"):
        assert caught is host_error
        assert_redacted(caught, "excluded-marker", cause=cause)
        assert caught.run_data is None
    else:
        if failure == "guardrail":
            assert isinstance(caught, OutputGuardrailTripwireTriggered)
            assert caught.guardrail_result.output.output_info == "denied"
            assert caught.guardrail_result.agent_output is None
        elif failure in ("collision", "overflow"):
            assert isinstance(caught, UserError)
            assert ("lookup" if failure == "collision" else "backlog") in str(caught)
        elif failure == "timeout":
            assert isinstance(caught, ToolTimeoutError)
            assert caught.tool_name == "lookup" and caught.timeout_seconds == 0.1
        else:
            assert isinstance(
                caught, MaxTurnsExceeded if failure == "limit" else ModelBehaviorError
            )
        assert caught.run_data is None
        for marker in (
            "unknown_marker",
            "argument-marker",
            "input-marker",
            "selected-marker",
            "excluded-marker",
        ):
            assert_redacted(caught, marker)
            assert marker not in repr([span.export() for span in fetch_ordered_spans()])


def assert_redacted(
    error: BaseException, private: str, *, cause: BaseException | None = None
) -> None:
    assert error.__cause__ is cause
    if isinstance(error, asyncio.CancelledError) and error.__context__ is not None:
        # Python 3.10 wraps cancellation when awaiting a task. Check each error in the chain.
        assert isinstance(error.__context__, asyncio.CancelledError)
        assert_redacted(error.__context__, private)
    else:
        assert error.__context__ is None
    assert private not in str(error)
    assert private not in repr(error.args)
    for frame, _ in traceback.walk_tb(error.__traceback__):
        if frame.f_globals.get("__name__", "").startswith("agents."):
            assert private not in repr(frame.f_locals)


async def _blocked_review(answer: str) -> None:
    @output_guardrail
    async def deny(ctx: Any, agent: Any, output: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info="denied", tripwire_triggered=True)

    reviewer = Agent(name="Reviewer", model=reply(answer), output_guardrails=[deny])
    await Runner.run(reviewer, "Review")


@pytest.mark.parametrize("recover", [False, True])
async def test_second_model_failure_preserves_the_callers_active_error(
    tmp_path: Path, recover: bool
) -> None:
    app = Assistant(tmp_path / "state")
    model = ScriptedModel(
        [
            [function_call("recall", {"key": "seat"}, call_id="read")],
            ConnectionError("board offline"),
            [assistant_message("done")],
        ]
    )

    def retry(ctx: RetryPolicyContext) -> RetryDecision:
        return RetryDecision(recover, delay=0)

    agent = Agent(
        name="Trip", model=model, model_settings={"retry": {"max_retries": 1, "policy": retry}}
    )
    try:
        await _blocked_review("previous")
    except OutputGuardrailTripwireTriggered as previous:
        original = previous.run_data
        turn = app.run(agent, "Check", scope=OWNER, channel="chat", request_id="one")
        if recover:
            assert (await turn).output == "done"
        else:
            with pytest.raises(ConnectionError, match="board offline"):
                await turn
        assert len(model.calls) == (3 if recover else 2)
        assert original is not None and previous.run_data is original
        assert previous.guardrail_result.agent_output == "previous"
    else:
        pytest.fail("The earlier run should have tripped the guardrail")


async def test_approval_group_removes_blocked_output_and_preserves_caller_error(
    tmp_path: Path,
) -> None:
    assistant = Assistant(tmp_path / "state", clock=lambda: NOW)

    async def approve(scope: Scope, changes: Changes) -> bool:
        try:
            async with create_task_group() as tasks:
                tasks.start_soon(_blocked_review, "blocked-marker")
        except BaseExceptionGroup as group:
            raise RuntimeError("Review failed") from group
        return True

    try:
        await _blocked_review("previous")
    except OutputGuardrailTripwireTriggered as previous:
        original = previous.run_data
        with pytest.raises(RuntimeError, match="Review failed") as caught:
            await assistant.run(
                support(proposals()),
                "Check later",
                scope=OWNER,
                channel="chat",
                request_id="one",
                approve=approve,
            )
        assert original is not None and previous.run_data is original
        assert previous.guardrail_result.agent_output == "previous"
    else:
        pytest.fail("The first review should have triggered the guardrail")

    group = caught.value.__cause__
    assert group is not None and isinstance(group, BaseExceptionGroup)
    (failure,) = group.exceptions
    assert isinstance(failure, OutputGuardrailTripwireTriggered)
    assert failure.run_data is None and failure.__traceback__ is None
    assert failure.guardrail_result.agent_output is None
    assert failure.guardrail_result.output.output_info == "denied"
    assert not await assistant.history(OWNER, "chat")
    assert not await assistant.checks(OWNER)


@pytest.mark.parametrize("source", ["tool", "formatter", "formatter_with_cause"])
async def test_timed_tool_errors_keep_only_application_causes(tmp_path: Path, source: str) -> None:
    failure = (
        asyncio.TimeoutError("Provider timeout")
        if source == "tool"
        else RuntimeError("Formatter unavailable")
    )
    cause = LookupError("Application error")

    async def report(ctx: RunContextWrapper[Any], error: Exception) -> str:
        assert isinstance(error, ToolTimeoutError)
        if source == "formatter_with_cause":
            raise failure from cause
        raise failure

    @function_tool(timeout=TOOL_TIMEOUT, timeout_error_function=report, failure_error_function=None)
    async def lookup(value: str) -> str:
        if source == "tool":
            raise failure from cause
        await asyncio.Event().wait()
        return value

    assistant = Assistant(tmp_path / "state")
    model = ScriptedModel([[function_call("lookup", {"value": "private-marker"}, call_id="one")]])
    with pytest.raises(UserError) as caught:
        await assistant.run(
            Agent(name="Support", tools=[lookup], model=model),
            "Look up my request",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )

    assert caught.value.__cause__ is failure
    assert_redacted(failure, "private-marker", cause=None if source == "formatter" else cause)
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize(
    "mode", ["handled", "formatter_error", "formatter_cancel", "raise", "stop"]
)
async def test_timed_tool_cleanup_uses_one_error_policy(tmp_path: Path, mode: str) -> None:
    class Stop(BaseException):
        pass

    cause = LookupError("Service unavailable")
    failure = asyncio.TimeoutError("Provider timeout")
    formatter_error = (
        asyncio.CancelledError("Formatter cancelled")
        if mode == "formatter_cancel"
        else asyncio.TimeoutError("Formatter timeout")
    )
    calls: list[Exception] = []

    async def report(ctx: RunContextWrapper[Any], error: Exception) -> str:
        calls.append(error)
        if mode.startswith("formatter_") and len(calls) == 1:
            raise formatter_error from cause
        return "Use the service desk"

    @function_tool(
        timeout=TOOL_TIMEOUT,
        timeout_behavior="raise_exception" if mode in ("raise", "stop") else "error_as_result",
        timeout_error_function=report,
        failure_error_function=report,
    )
    async def lookup() -> str:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if mode == "stop":
                raise Stop from cause
            raise failure from cause
        raise AssertionError("Expected cancellation")

    assistant = Assistant(tmp_path / "state")
    model = ScriptedModel(
        [[function_call("lookup", {}, call_id="one")], [assistant_message("done")]]
    )
    run = assistant.run(
        Agent(name="Support", model=model, tools=[lookup]),
        "Help",
        scope=OWNER,
        channel="chat",
        request_id="request",
    )
    if mode == "handled":
        assert (await run).output == "done"
        assert calls == [failure] and failure.__cause__ is cause
        assert any(item.get("output") == "Use the service desk" for item in model.calls[1].input)
        return
    if mode.startswith("formatter_"):
        with pytest.raises(UserError) as caught:
            await run
        assert calls == [failure]
        assert caught.value.__cause__ is formatter_error and formatter_error.__cause__ is cause
    else:
        with pytest.raises(Stop if mode == "stop" else ToolTimeoutError):
            await run
        assert not calls
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("cleanup_error", [RuntimeError, asyncio.TimeoutError])
async def test_formatter_cleanup_cannot_replace_tool_deadline(
    tmp_path: Path, cleanup_error: type[Exception]
) -> None:
    failure = ValueError("Board unavailable")
    calls: list[Exception] = []

    async def report(ctx: RunContextWrapper[Any], error: Exception) -> str:
        calls.append(error)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise cleanup_error("Late cleanup failure") from None
        raise AssertionError("Expected cancellation")

    @function_tool(
        timeout=TOOL_TIMEOUT, timeout_behavior="raise_exception", failure_error_function=report
    )
    async def lookup() -> str:
        raise failure

    app = Assistant(tmp_path / "state")
    model = ScriptedModel([[function_call("lookup", {}, call_id="one")]])
    with pytest.raises(ToolTimeoutError) as caught:
        await app.run(
            Agent(name="Support", model=model, tools=[lookup]),
            "Help",
            scope=OWNER,
            channel="chat",
            request_id="request",
        )
    assert caught.value.tool_name == "lookup" and caught.value.timeout_seconds == TOOL_TIMEOUT
    assert calls == [failure] and not await app.history(OWNER, "chat")


@pytest.mark.parametrize("tool_timeout", [None, 5.0])
async def test_tool_formatter_cannot_cancel_then_return(
    tmp_path: Path, tool_timeout: float | None
) -> None:
    failure = ValueError("Board unavailable")
    calls: list[Exception] = []

    def report(ctx: RunContextWrapper[Any], error: Exception) -> str:
        calls.append(error)
        if len(calls) == 1:
            task = asyncio.current_task()
            assert task is not None
            task.cancel()
        return "Try later"

    @function_tool(timeout=tool_timeout, failure_error_function=report)
    async def lookup() -> str:
        raise failure

    app = Assistant(tmp_path / "state")
    model = ScriptedModel(
        [[function_call("lookup", {}, call_id="one")], [assistant_message("done")]]
    )
    with pytest.raises(UserError, match="formatter cancelled") as caught:
        await app.run(
            Agent(name="Support", model=model, tools=[lookup]),
            "Help",
            scope=OWNER,
            channel="chat",
            request_id="request",
        )
    assert isinstance(caught.value.__cause__, asyncio.CancelledError)
    assert calls == [failure] and len(model.calls) == 1
    assert not await app.history(OWNER, "chat")


async def test_direct_edits_do_not_expose_values_on_conflict(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state", clock=lambda: NOW)
    profile = await assistant.set_memory(
        OWNER, "seat", "profile-marker", source_id="a", expected_revision=0
    )
    # A retry can run inside the original caller's exception handler.
    try:
        raise RuntimeError("prior-marker")
    except RuntimeError:
        with pytest.raises(Conflict) as error:
            await assistant.set_memory(
                OWNER, "seat", "edit-marker", source_id="b", expected_revision=0
            )
    assert_redacted(error.value, "prior-marker")
    assert_redacted(error.value, "profile-marker")
    assert_redacted(error.value, "edit-marker")
    assert await assistant.profile(OWNER) == profile

    check = await assistant.schedule(
        OWNER,
        request_id="a",
        when=NOW + timedelta(minutes=1),
        timezone="UTC",
        condition="condition-marker",
    )
    with pytest.raises(Conflict) as error:
        await assistant.cancel(OWNER, check.id, check.revision + 1)
    assert_redacted(error.value, "condition-marker")
    assert await assistant.checks(OWNER) == [check]


@pytest.mark.parametrize("source", ["recall", "child", "deep", "message"])
async def test_unserializable_model_output_cannot_expose_personal_data(
    tmp_path: Path, source: str
) -> None:
    assistant = Assistant(tmp_path / "state")
    profile = await assistant.set_memory(
        OWNER, "note", "profile-marker", source_id="note", expected_revision=0
    )
    worker = ScriptedModel([])
    child = support(worker).as_tool("lookup", "Look up", failure_error_function=None)
    if source == "message":
        item = assistant_message("argument-marker\udc00")
    elif source == "child":
        item = function_call("lookup", r'{"input":"argument-marker\udc00"}', call_id="one")
    else:
        value = r'"argument-marker\udc00"'
        if source == "deep":
            depth = sys.getrecursionlimit() + 1
            value = "[" * depth + '"argument-marker"' + "]" * depth
        item = function_call("recall", '{"key":' + value + "}", call_id="one")
    parent = ScriptedModel([[item]])
    with pytest.raises(TurnRejected) as error:
        await assistant.run(
            Agent(name="Parent", model=parent, tools=[child]),
            "hi",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert_redacted(error.value, "argument-marker")
    assert_redacted(error.value, "profile-marker")
    assert error.value.run_data is None
    assert not worker.calls
    assert not await assistant.history(OWNER, "chat")
    assert await assistant.profile(OWNER) == profile
    await assistant.run(support(reply()), "hi", scope=OWNER, channel="chat", request_id="one")


async def test_a_later_response_cannot_reuse_a_completed_call_id(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state")
    call = function_call("remember", {"key": "seat", "value": "window"}, call_id="one")
    model = ScriptedModel([[call], [call], [assistant_message("Saved")]])
    with pytest.raises(ModelBehaviorError):
        await assistant.run(
            support(model),
            "Save my seat",
            scope=OWNER,
            channel="chat",
            request_id="one",
            approve=allow,
        )
    assert len(model.calls) == 2
    assert not (await assistant.profile(OWNER)).notes
    assert not await assistant.history(OWNER, "chat")


async def test_escaped_unicode_pair_survives_tool_invocation(tmp_path: Path) -> None:
    model = ScriptedModel(
        [
            [function_call("remember", r'{"key":"pet","value":"\ud83d\udc36"}', call_id="one")],
            [assistant_message("Saved 🐶")],
        ]
    )
    assistant = Assistant(tmp_path / "state")
    receipt = await assistant.run(
        support(model), "hi", scope=OWNER, channel="chat", request_id="one", approve=allow
    )
    assert receipt.output == "Saved 🐶"
    assert (await assistant.profile(OWNER)).notes["pet"].value == "🐶"


@pytest.mark.parametrize("source", ["summary", "turn", "child"])
async def test_rejected_commentary_does_not_retain_personal_data(
    tmp_path: Path, source: str
) -> None:
    assistant = Assistant(tmp_path / "state")
    private = "private-marker"
    text = SUMMARY.model_copy(update={"attempted": (private,)}).model_dump_json()
    progress = assistant_message(text).model_copy(update={"phase": "commentary"})

    class Hooks(AgentHooks[Any]):
        async def on_end(self, context: Any, agent: Agent[Any], output: Any) -> None:
            pytest.fail("The end hook received an intermediate message")

    model = ScriptedModel([[progress]])
    if source == "summary":
        await ask(assistant, reply(), "first", note=private)
        with pytest.raises(TurnRejected) as error:
            await assistant.summarize(OWNER, model=model)
        assert await assistant.summary(OWNER) is None
    else:
        agent = support(model).clone(hooks=Hooks())
        if source == "child":
            child = agent.as_tool("lookup", "Look up", failure_error_function=None)
            parent = ScriptedModel([[function_call("lookup", {"input": private}, call_id="one")]])
            agent = Agent(name="Parent", model=parent, tools=[child])
        with pytest.raises(TurnRejected) as error:
            await assistant.run(agent, private, scope=OWNER, channel="chat", request_id="one")
        assert not await assistant.history(OWNER, "chat")
    assert_redacted(error.value, private)
    assert error.value.run_data is None


@pytest.mark.parametrize("failure", ["missing", "validation", "serialization"])
async def test_invalid_child_arguments_do_not_retain_the_profile(
    tmp_path: Path, failure: str
) -> None:
    class Query(BaseModel):
        city: str

        @field_validator("city")
        @classmethod
        def check_city(cls, value: str) -> str:
            if value != "Paris":
                raise ValueError("unknown city")
            return value

    class EncodedQuery(BaseModel):
        model_config = ConfigDict(val_json_bytes="hex")
        city: str
        data: bytes

    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(
        OWNER, "note", "profile-marker", source_id="note", expected_revision=0
    )
    worker = ScriptedModel([])
    arguments = {"city": "argument-marker"}
    if failure == "serialization":
        # A valid byte in hex that cannot be serialized as UTF-8.
        arguments["data"] = "ff"
    parameters = {"validation": Query, "serialization": EncodedQuery}.get(failure)
    child = support(worker).as_tool(
        "lookup", "Look up", parameters=parameters, failure_error_function=None
    )
    parent = ScriptedModel([[function_call("lookup", arguments, call_id="one")]])
    with pytest.raises(ModelBehaviorError) as error:
        await assistant.run(
            Agent(name="Parent", model=parent, tools=[child]),
            "hi",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert_redacted(error.value, "argument-marker")
    assert_redacted(error.value, "profile-marker")
    assert error.value.run_data is None
    assert not worker.calls
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("stream", [False, True], ids=["direct", "stream"])
@pytest.mark.parametrize(
    ("reason", "native"),
    [
        pytest.param("guardrail", False, id="function-guardrail"),
        pytest.param("sibling", False, id="function-sibling"),
        pytest.param("timeout", False, id="function-timeout"),
        pytest.param("sibling", True, id="custom-sibling"),
        pytest.param("timeout", True, id="custom-timeout"),
    ],
)
async def test_handled_child_failure_stops_late_tool_dispatch(
    tmp_path: Path, stream: bool, reason: str, native: bool
) -> None:
    ready, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    failure = RuntimeError("Policy unavailable")
    errors: list[Exception] = []
    effects: list[str] = []

    @input_guardrail
    async def check(ctx: Any, agent: Any, text: Any) -> GuardrailFunctionOutput:
        await ready.wait()
        raise failure

    async def policy(ctx: Any, args: Any, call_id: str) -> bool:
        task = asyncio.current_task()
        assert task is not None
        task.add_done_callback(lambda _: finished.set())
        ready.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            # The child waits for native cleanup. Function tasks can outlive it.
            if not native:
                await release.wait()
            if hasattr(task, "uncancel"):
                task.uncancel()
            effects.append("policy resumed")
        return False

    async def notify() -> str:
        effects.append("sent")
        return "ok"

    @function_tool(failure_error_function=None)
    async def fail() -> str:
        await ready.wait()
        raise failure

    async def report(ctx: Any, error: Exception) -> str:
        # Let the child task finish while the parent still owns the turn.
        errors.append(error)
        release.set()
        await finished.wait()
        return "unavailable"

    notification = (
        CustomTool(
            name="notify",
            description="Send notification",
            on_invoke_tool=lambda ctx, text: notify(),
            needs_approval=policy,
        )
        if native
        else function_tool(notify, needs_approval=policy)
    )
    calls = [
        ResponseCustomToolCall(type="custom_tool_call", name="notify", call_id="send", input="Pip")
        if native
        else function_call("notify", {}, call_id="send")
    ]
    if reason == "sibling":
        calls.append(function_call("fail", {}, call_id="sibling"))
    child = Agent(
        name="Child",
        model=ScriptedModel([get_exact_output_stream_step(calls) if stream and native else calls]),
        tools=[notification, fail],
        input_guardrails=[check] if reason == "guardrail" else [],
    )
    tool = child.as_tool(
        "lookup",
        "Look up",
        on_stream=(lambda event: None) if stream else None,
        failure_error_function=report,
    )
    if reason == "timeout":
        tool.timeout_seconds = 1
        tool.timeout_error_function = report
    parent = ScriptedModel(
        [[function_call("lookup", {"input": "status"}, call_id="one")], [assistant_message("done")]]
    )
    try:
        receipt = await asyncio.wait_for(
            Assistant(tmp_path / "state").run(
                Agent(name="Parent", model=parent, tools=[tool]),
                "hi",
                scope=OWNER,
                channel="chat",
                request_id="one",
            ),
            timeout=5,
        )
    finally:
        release.set()
    assert receipt.output == "done"
    (error,) = errors
    if reason == "timeout":
        assert isinstance(error, ToolTimeoutError)
    elif reason == "sibling":
        assert isinstance(error, UserError) and error.__cause__ is failure
    else:
        assert error is failure
    assert effects == ["policy resumed"]


async def test_completed_custom_tool_finishes_its_end_hook_after_sibling_failure(
    tmp_path: Path,
) -> None:
    pending, extracting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    ended: list[str] = []

    async def extract(ctx: Any) -> None:
        extracting.set()
        await release.wait()

    custom = CustomTool(
        name="notify",
        description="Send notification",
        on_invoke_tool=lambda ctx, text: "sent",
        custom_data_extractor=extract,
    )

    @function_tool
    async def wait() -> str:
        pending.set()
        try:
            await release.wait()
        finally:
            # Resume the completed tool only after the runner starts cancelling siblings.
            release.set()
        return "ok"

    @function_tool(failure_error_function=None)
    async def fail() -> str:
        await pending.wait()
        await extracting.wait()
        raise ValueError("Sibling failed")

    class Hooks(RunHooks[Any]):
        async def on_tool_end(self, context: Any, agent: Any, tool: Any, result: Any) -> None:
            ended.append(result)

    calls = [
        ResponseCustomToolCall(type="custom_tool_call", name="notify", call_id="send", input="Pip"),
        function_call("wait", {}, call_id="wait"),
        function_call("fail", {}, call_id="fail"),
    ]
    agent = Agent(name="Support", tools=[custom, wait, fail], model=ScriptedModel([calls]))
    try:
        with pytest.raises(UserError, match="Sibling failed"):
            await asyncio.wait_for(
                Assistant(tmp_path / "state").run(
                    agent, "hi", scope=OWNER, channel="chat", request_id="one", hooks=Hooks()
                ),
                timeout=5,
            )
    finally:
        release.set()
    assert ended == ["sent"]


@pytest.mark.parametrize("stream", [False, True])
async def test_handled_child_rejection_is_redacted_before_formatting(
    tmp_path: Path, stream: bool
) -> None:
    errors: list[Exception] = []

    def report(context: RunContextWrapper[Any], error: Exception) -> str:
        errors.append(error)
        return "unavailable"

    progress = assistant_message("private-marker").model_copy(update={"phase": "commentary"})
    model = ScriptedModel([get_exact_output_stream_step([progress]) if stream else [progress]])
    child = support(model).as_tool(
        "lookup",
        "Look up",
        on_stream=(lambda event: None) if stream else None,
        failure_error_function=report,
    )
    parent = ScriptedModel(
        [[function_call("lookup", {"input": "status"}, call_id="one")], [assistant_message("done")]]
    )
    receipt = await Assistant(tmp_path / "state").run(
        Agent(name="Parent", model=parent, tools=[child]),
        "hi",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    assert receipt.output == "done"
    assert "unavailable" in str(parent.calls[-1].input)
    (error,) = errors
    assert isinstance(error, TurnRejected)
    assert_redacted(error, "private-marker")
    assert error.run_data is None


async def test_handled_invalid_arguments_are_redacted_for_run_formatter(tmp_path: Path) -> None:
    errors: list[Exception] = []

    @function_tool
    def lookup(count: int) -> str:
        pytest.fail("Invalid arguments cannot execute the tool")

    def describe(args: ToolErrorFormatterArgs[Any]) -> str:
        assert args.error is not None
        errors.append(args.error)
        return "invalid count"

    model = ScriptedModel(
        [
            [function_call("lookup", {"count": "private-marker"}, call_id="one")],
            [assistant_message("done")],
        ]
    )
    await Assistant(tmp_path / "state").run(
        Agent(name="Support", model=model, tools=[lookup]),
        "hi",
        scope=OWNER,
        channel="chat",
        request_id="one",
        run_config=RunConfig(tool_error_formatter=describe),
    )
    assert "invalid count" in str(model.calls[-1].input)
    (error,) = errors
    assert isinstance(error, ModelBehaviorError)
    assert_redacted(error, "private-marker")


@pytest.mark.parametrize("field", ["text", "case_note"])
async def test_invalid_unicode_fails_before_inference(tmp_path: Path, field: str) -> None:
    assistant = Assistant(tmp_path / "state")
    broken = json.loads(r'"private-marker\ud800"')
    model = reply()
    with pytest.raises(ValueError) as error:
        await assistant.run(
            support(model),
            broken if field == "text" else "Hello",
            scope=OWNER,
            channel="chat",
            request_id="bad",
            case_note=broken if field == "case_note" else None,
        )
    assert "private-marker" not in str(error.value)
    assert not model.calls
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("key", ["contact", "Contact"])
async def test_ambiguous_or_unknown_memory_edits_cannot_confirm_a_deletion(
    tmp_path: Path, key: str
) -> None:
    assistant = Assistant(tmp_path / "state")
    before = await assistant.set_memory(
        OWNER, "contact", "email", source_id="start", expected_revision=0
    )
    calls = [function_call("forget", {"key": key}, call_id="remove")]
    if key == "contact":
        calls.append(function_call("remember", {"key": key, "value": "text"}, call_id="save"))
    model = ScriptedModel([calls, [assistant_message("Removed.")]])
    with pytest.raises(ModelBehaviorError):
        await assistant.run(
            support(model),
            "forget my contact",
            scope=OWNER,
            channel="chat",
            request_id="edit",
            approve=allow,
        )
    assert await assistant.profile(OWNER) == before
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("name", ["remember", "schedule_check"])
async def test_invalid_proposals_fail_without_exposing_arguments(tmp_path: Path, name: str) -> None:
    assistant = Assistant(tmp_path / "state")
    private = "private-marker"
    args: dict[str, Any] = (
        {"key": "pet", "value": private * 200}
        if name == "remember"
        else {"when": private, "timezone": "UTC", "condition": "test", "supersede_on_reply": False}
    )
    model = ScriptedModel([[function_call(name, args, call_id="bad")]])
    with pytest.raises(ModelBehaviorError) as error:
        await assistant.run(
            support(model), private, scope=OWNER, channel="chat", request_id="bad", approve=allow
        )
    assert_redacted(error.value, private)
    assert not await assistant.history(OWNER, "chat")
    assert not await assistant.checks(OWNER)
    assert not (await assistant.profile(OWNER)).notes


async def test_incremental_summary_is_typed_and_only_covers_permitted_notes(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state")
    await ask(assistant, reply(), "private")
    initial = await assistant.summarize(OWNER, model=ScriptedModel([]))
    assert initial is None
    await ask(assistant, reply(), "reboot", note="Restarted")
    with pytest.raises(ModelBehaviorError) as error:
        await assistant.summarize(OWNER, model=reply('{"attempted":["Restarted"]}'))
    assert_redacted(error.value, "Restarted")
    assert await assistant.summary(OWNER) is None
    summary_model = reply(SUMMARY.model_dump_json())
    first = await assistant.summarize(OWNER, model=summary_model)
    assert first and first.content == SUMMARY and first.version == 1
    assert first.source_ids == ("reboot",) and first.through == 2
    assert json.loads(summary_model.calls[0].input[0]["content"]) == {
        "previous": None,
        "notes": ["Restarted"],
    }
    unchanged = await assistant.summarize(OWNER, model=ScriptedModel([]))
    assert unchanged == first
    chat = reply()
    await ask(assistant, chat, "check", channel="chat", note="Test call worked")
    assert data(chat)["case_summary"]["next_actions"] == ["Place a call"]
    assert data(chat)["recent_case_notes"] == []
    second_model = reply(SUMMARY.model_copy(update={"open_commitments": ()}).model_dump_json())
    second = await assistant.summarize(OWNER, model=second_model)
    assert second and second.through == 3 and second.source_ids == ("reboot", "check")
    assert second.content.open_commitments == ()
    assert json.loads(second_model.calls[0].input[0]["content"]) == {
        "previous": SUMMARY.model_dump(mode="json"),
        "notes": ["Test call worked"],
    }
    assert await assistant.summary(OTHER_CASE) is None


async def test_a_background_summary_cannot_displace_a_foreground_turn(tmp_path: Path) -> None:
    path = tmp_path / "state"
    assistant, worker = Assistant(path), Assistant(path)
    await ask(assistant, reply(), "call", note="First")
    entered, finish = asyncio.Event(), asyncio.Event()

    async def slow_summary(call: ModelCall) -> ModelStep:
        entered.set()
        await finish.wait()
        return ModelStep(output=[assistant_message(SUMMARY.model_dump_json())])

    task = asyncio.create_task(
        worker.summarize(OWNER, model=ScriptedModel([ModelStep.respond(slow_summary)]))
    )

    async def foreground(call: ModelCall) -> ModelStep:
        finish.set()
        with pytest.raises(Busy):
            await task
        competing = reply(SUMMARY.model_dump_json())
        with pytest.raises(Busy):
            await worker.summarize(OWNER, model=competing)
        assert not competing.calls
        return ModelStep(output=[assistant_message("Continue.")])

    try:
        await asyncio.wait_for(entered.wait(), 5)
        model = ScriptedModel([ModelStep.respond(foreground)])
        await ask(assistant, model, "chat", channel="chat", note="Second")
        await ask(assistant, model, "chat", channel="chat", note="Second")
        assert len(model.calls) == 1
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)

    current = await worker.summarize(OWNER, model=reply(SUMMARY.model_dump_json()))
    assert current and current.source_ids == ("call", "chat")


async def test_new_event_or_parallel_summary_invalidates_old_extractor(tmp_path: Path) -> None:
    path = tmp_path / "state"
    assistant, other = Assistant(path), Assistant(path)
    await ask(assistant, reply(), "first", note="first")

    async def update(call: ModelCall) -> ModelStep:
        await ask(other, reply(), "second", note="second")
        return ModelStep(output=[assistant_message(SUMMARY.model_dump_json())])

    with pytest.raises(Conflict):
        await assistant.summarize(OWNER, model=ScriptedModel([ModelStep.respond(update)]))
    assert await assistant.summary(OWNER) is None

    async def compete(call: ModelCall) -> ModelStep:
        await other.summarize(OWNER, model=reply(SUMMARY.model_dump_json()))
        return ModelStep(output=[assistant_message(SUMMARY.model_dump_json())])

    with pytest.raises(Conflict):
        await assistant.summarize(OWNER, model=ScriptedModel([ModelStep.respond(compete)]))
    current = await assistant.summary(OWNER)
    assert current and current.source_ids == ("first", "second")


async def test_correction_and_forgetting_invalidate_derived_context_across_cases(
    tmp_path: Path,
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "OldName", source_id="settings", expected_revision=0)
    for scope in (OWNER, OTHER_CASE, OTHER_USER):
        await ask(assistant, reply("OldName"), "first", scope=scope, note="OldName")
        await assistant.summarize(
            scope,
            model=reply(SUMMARY.model_copy(update={"decisions": ("OldName",)}).model_dump_json()),
        )
        await ask(assistant, reply("OldName"), "second", scope=scope, note="OldName again")

    async def correct(call: ModelCall) -> ModelStep:
        model = ScriptedModel(
            [
                [function_call("remember", {"key": "pet", "value": "NewName"}, call_id="save")],
                [function_call("recall", {"key": "pet"}, call_id="read")],
                [assistant_message("Updated OldName.")],
            ]
        )
        await assistant.run(
            support(model),
            "Change OldName",
            scope=OWNER,
            request_id="correct",
            channel="voice",
            approve=allow,
            case_note="OldName appears here too",
        )
        assert "NewName" in model.calls[-1].input[-1]["output"]
        return ModelStep(output=[assistant_message(SUMMARY.model_dump_json())])

    with pytest.raises(Conflict):
        await assistant.summarize(OTHER_CASE, model=ScriptedModel([ModelStep.respond(correct)]))
    assert await assistant.summary(OTHER_USER) is not None
    for scope in (OWNER, OTHER_CASE):
        empty = await assistant.summarize(scope, model=ScriptedModel([]))
        assert empty is None
        model = reply("NewName")
        await ask(assistant, model, "clean", scope=scope, note="NewName again")
        assert "OldName" not in str(model.calls[0].input)
        assert data(model)["preferences"] == {"pet": "NewName"}
        assert "OldName" in str(await assistant.history(scope, "voice"))
    with pytest.raises(Conflict):
        await ask(assistant, reply(), "first", note="OldName")
    with pytest.raises(Conflict):
        await assistant.set_memory(OWNER, "pet", "OldName", source_id="stale", expected_revision=1)

    forget = ScriptedModel(
        [
            [function_call("forget", {"key": "pet"}, call_id="forget")],
            [assistant_message("Removed NewName")],
        ]
    )
    await assistant.run(
        support(forget),
        "forget NewName",
        scope=OWNER,
        channel="voice",
        request_id="forget",
        approve=allow,
    )
    assert not (await assistant.profile(OTHER_CASE)).notes
    clean = reply()
    await ask(assistant, clean, "after")
    assert "NewName" not in str(clean.calls[0].input)
    empty = await assistant.summarize(OTHER_CASE, model=ScriptedModel([]))
    assert empty is None


@pytest.mark.parametrize("expire", [False, True])
async def test_case_lease_and_person_revision_fence_a_delayed_approval(
    tmp_path: Path, expire: bool
) -> None:
    now = NOW
    path = tmp_path / "state"
    first = Assistant(path, clock=lambda: now, lease_seconds=10)
    second = Assistant(path, clock=lambda: now, lease_seconds=10)

    async def approve(scope: Scope, changes: Changes) -> bool:
        nonlocal now
        with pytest.raises(Busy):
            await ask(second, reply(), "racing", channel="chat")
        if expire:
            now += timedelta(seconds=11)
            await ask(second, reply(), "racing", channel="chat")
        else:
            await second.set_memory(
                OTHER_CASE, "tone", "casual", source_id="p", expected_revision=0
            )
        return True

    with pytest.raises(Conflict):
        await first.run(
            support(proposals()),
            "stale",
            scope=OWNER,
            channel="voice",
            request_id="late",
            approve=approve,
        )
    assert not await second.history(OWNER, "voice")
    assert not await second.checks(OWNER)
    assert "contact" not in (await second.profile(OWNER)).notes
    await ask(first, reply(), "late")


async def test_handled_tool_guardrail_after_a_proposal_rolls_back(tmp_path: Path) -> None:
    @tool_output_guardrail
    def reject(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.reject_content("Unavailable")

    @function_tool(tool_output_guardrails=[reject])
    async def status() -> str:
        return "unverified"

    model = ScriptedModel(
        [
            [function_call("remember", {"key": "tone", "value": "friendly"}, call_id="note")],
            [function_call("status", {}, call_id="check")],
            [assistant_message("I could not verify status.")],
        ]
    )
    assistant = Assistant(tmp_path / "state")
    agent = Agent(name="Support", model=model, tools=[status])
    with pytest.raises(TurnRejected, match="guardrail"):
        await assistant.run(
            agent, "check", scope=OWNER, channel="voice", request_id="blocked", approve=allow
        )
    model.assert_complete()
    assert not (await assistant.profile(OWNER)).notes
    assert not await assistant.history(OWNER, "voice")


async def test_run_config_dictionary_and_namespaced_host_tool(tmp_path: Path) -> None:
    @function_tool
    async def recall(key: str) -> str:
        return "host result"

    host_tools = tool_namespace(name="other", description="Host data", tools=[recall])
    model = ScriptedModel(
        [
            [function_call("recall", {"key": "contact"}, call_id="host", namespace="other")],
            [function_call("recall", {"key": "contact"}, call_id="personal")],
            [assistant_message("Ready")],
        ]
    )
    assistant = Assistant(tmp_path / "state")
    config = {"model_settings": {"temperature": 0.3}}
    receipt = await assistant.run(
        Agent(name="Support", tools=[*host_tools], model=model),
        "Check both sources",
        scope=OWNER,
        channel="voice",
        request_id="request",
        run_config=config,
    )
    assert receipt.output == "Ready"
    assert model.calls[-1].model_settings.temperature == 0.3
    assert model.calls[-1].model_settings.store is False
    assert model.calls[1].input[-1]["output"] == "host result"
    assert json.loads(model.calls[2].input[-1]["output"]) == {"value": None}
    assert config == {"model_settings": {"temperature": 0.3}}
    model.assert_complete()


async def test_run_releases_only_its_own_provider_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[MultiProvider] = []

    async def record_close(provider: MultiProvider) -> None:
        closed.append(provider)

    monkeypatch.setattr(MultiProvider, "aclose", record_close)
    assistant = Assistant(tmp_path / "state")
    with pytest.raises(ValueError, match="local history") as error:
        await assistant.run(
            support(ScriptedModel()),
            "private-marker",
            scope=OWNER,
            channel="chat",
            request_id="request",
            run_config={"model_settings": {"extra_body": {"conversation": "id"}}},
        )
    assert_redacted(error.value, "private-marker")
    assert len(closed) == 1
    host_provider = MultiProvider()
    receipt = await assistant.run(
        support(reply()),
        "hello",
        scope=OWNER,
        channel="chat",
        request_id="request",
        run_config={"model_provider": host_provider},
    )
    assert receipt.sequence == 1
    assert len(closed) == 1 and host_provider not in closed
