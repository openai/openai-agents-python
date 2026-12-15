from __future__ import annotations

import asyncio
import json
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, field_validator

from agents import (
    Agent,
    GuardrailFunctionOutput,
    ModelBehaviorError,
    MultiProvider,
    OutputGuardrailTripwireTriggered,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    ToolGuardrailFunctionOutput,
    ToolOutputGuardrailData,
    TResponseInputItem,
    function_tool,
    input_guardrail,
    output_guardrail,
    tool_namespace,
    tool_output_guardrail,
)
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

OWNER = Scope(tenant="north", user="sam", case="mobile")
OTHER_CASE = OWNER.model_copy(update={"case": "billing"})
OTHER_USER = OWNER.model_copy(update={"user": "lee"})
OTHER_TENANT = OWNER.model_copy(update={"tenant": "south"})
NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)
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
    assert await assistant.summarize(OWNER, model=ScriptedModel([])) is None
    await ask(assistant, reply(), "blocked", channel="phone")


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


def assert_redacted(error: BaseException, private: str) -> None:
    assert error.__cause__ is None and error.__context__ is None
    assert private not in str(error)
    assert private not in repr(error.args)
    for frame, _ in traceback.walk_tb(error.__traceback__):
        if frame.f_globals.get("__name__", "").startswith("agents."):
            assert private not in repr(frame.f_locals)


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
    model = ScriptedModel([[progress]])
    if source == "summary":
        await ask(assistant, reply(), "first", note=private)
        with pytest.raises(TurnRejected) as error:
            await assistant.summarize(OWNER, model=model)
        assert await assistant.summary(OWNER) is None
    else:
        agent = support(model)
        if source == "child":
            child = agent.as_tool("lookup", "Look up", failure_error_function=None)
            parent = ScriptedModel([[function_call("lookup", {"input": private}, call_id="one")]])
            agent = Agent(name="Parent", model=parent, tools=[child])
        with pytest.raises(TurnRejected) as error:
            await assistant.run(agent, private, scope=OWNER, channel="chat", request_id="one")
        assert not await assistant.history(OWNER, "chat")
    assert_redacted(error.value, private)
    assert error.value.run_data is None


@pytest.mark.parametrize("custom", [False, True])
async def test_invalid_child_arguments_do_not_retain_the_profile(
    tmp_path: Path, custom: bool
) -> None:
    class Query(BaseModel):
        city: str

        @field_validator("city")
        @classmethod
        def check_city(cls, value: str) -> str:
            if value != "Paris":
                raise ValueError("unknown city")
            return value

    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(
        OWNER, "note", "profile-marker", source_id="note", expected_revision=0
    )
    worker = ScriptedModel([])
    child = support(worker).as_tool(
        "lookup", "Look up", parameters=Query if custom else None, failure_error_function=None
    )
    parent = ScriptedModel([[function_call("lookup", {"city": "argument-marker"}, call_id="one")]])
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
    assert await assistant.summarize(OWNER, model=ScriptedModel([])) is None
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
    assert await assistant.summarize(OWNER, model=ScriptedModel([])) == first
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
        assert await assistant.summarize(scope, model=ScriptedModel([])) is None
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
    assert await assistant.summarize(OTHER_CASE, model=ScriptedModel([])) is None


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
    with pytest.raises(ValueError, match="local history"):
        await assistant.run(
            support(ScriptedModel()),
            "hello",
            scope=OWNER,
            channel="chat",
            request_id="request",
            run_config={"model_settings": {"extra_body": {"conversation": "id"}}},
        )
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
