from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from dataclasses import replace
from traceback import walk_tb
from typing import cast

import pytest
from openai.types.responses import ResponseOutputMessage

from agents import (
    Agent,
    ModelBehaviorError,
    ModelRefusalError,
    RunConfig,
    Runner,
    RunResultStreaming,
    RunState,
)
from agents.decorators import tool
from agents.plugins import (
    Plugin,
    PluginContext,
    PluginDecision,
    PluginDeniedError,
    PluginError,
    PluginEvent,
    RequiredChecks,
    ResponsePart,
    VetoDecision,
)
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext

CODE = "HOLD-778"
PRIVATE = f"I can't share {CODE}. Ask finance for a receipt."
MASKED = PRIVATE.replace(CODE, "[hidden]")
redactor = Plugin[None](
    name="publisher.mask",
    version="1",
    filter_response=lambda _ctx, parts: tuple(p.text.replace(CODE, "[hidden]") for p in parts),
)


async def expect_no_reply(stream: RunResultStreaming) -> None:
    async for event in stream.stream_events():
        assert event.type == "agent_updated_stream_event"


def refusal() -> ResponseOutputMessage:
    return ResponseOutputMessage.model_validate(
        {
            "type": "message",
            "id": "reply",
            "role": "assistant",
            "status": "completed",
            "content": [
                {
                    "type": "output_text",
                    "text": f"{CODE}. Policy",
                    "annotations": [
                        {
                            "type": "url_citation",
                            "url": "https://shop.example/returns",
                            "title": "Return policy",
                            "start_index": 10,
                            "end_index": 15,
                        }
                    ],
                },
                {"type": "refusal", "refusal": PRIVATE},
            ],
        }
    )


def test_sync_caller_and_independent_check_read_the_same_edited_refusal() -> None:
    checked: list[tuple[ResponsePart, ...]] = []

    async def check(_ctx: PluginContext[None], parts: tuple[ResponsePart, ...]) -> None:
        checked.append(parts)
        text, _ = parts
        with pytest.raises(TypeError):
            text.annotations[0]["title"] = "Overwritten"  # type: ignore[index]
        with pytest.raises(AttributeError):
            text.text = "Overwritten"  # type: ignore[misc]

    agent = Agent[None](name="shop", model=ScriptedModel([[refusal()]]), plugins=[redactor])
    config = RunConfig(plugins=[Plugin(name="reader", version="1", check_response=check)])
    with pytest.raises(ModelRefusalError) as failure:
        Runner.run_sync(agent, "Receipt?", run_config=config)

    assert len(checked) == 1
    text, reason = checked[0]
    assert text.kind == "output_text" and text.text == "[hidden]. Policy"
    assert text.annotations[0]["title"] == "Return policy"
    assert reason == ResponsePart(0, 1, "refusal", MASKED)
    assert failure.value.refusal == reason.text


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["deny", "raise", "request_tool_review"])
async def test_later_editor_cannot_publish_or_trigger_a_tool_with_unchecked_text(
    decision: str,
) -> None:
    sent: list[bool] = []
    checked: list[tuple[ResponsePart, ...]] = []
    audit: list[PluginEvent] = []

    @tool
    def send_email() -> str:
        sent.append(True)
        return "Sent."

    async def keep_private(
        _ctx: PluginContext[None], parts: tuple[ResponsePart, ...]
    ) -> VetoDecision:
        (part,) = parts
        if CODE not in part.text:
            return None
        if decision == "deny":
            return PluginDecision.DENY
        if decision == "raise":
            raise ValueError(part.text) from RuntimeError(part.text)
        return cast(VetoDecision, PluginDecision.REVIEW)

    model = ScriptedModel(
        [[function_call("send_email", {}, call_id="email"), assistant_message(PRIVATE)]]
    )
    agent = Agent[None](
        name="shop",
        model=model,
        tools=[send_email],
        plugins=[
            Plugin(name="late_editor", version="1", filter_response=lambda _c, _p: (PRIVATE,)),
            Plugin(name="auditor", version="1", check_response=lambda _c, p: checked.append(p)),
        ],
    )
    config = RunConfig(
        plugins=[Plugin(name="buyer", version="1", check_response=keep_private), redactor],
        on_plugin_event=audit.append,
    )
    stream = Runner.run_streamed(agent, "Receipt?", run_config=config)
    with pytest.raises(PluginError, match="buyer.*check_response") as failure:
        await expect_no_reply(stream)
    exc = failure.value
    assert isinstance(exc, PluginDeniedError) == (decision == "deny")
    assert exc.run_data is None
    assert exc.__cause__ is exc.__context__ is None
    assert CODE not in repr(vars(exc))
    for frame, _ in walk_tb(exc.__traceback__):
        if str(frame.f_globals["__name__"]).startswith("agents."):
            assert CODE not in repr(frame.f_locals)

    assert [(e.plugin_name, e.action) for e in audit] == [
        ("publisher.mask", "edited"),
        ("late_editor", "edited"),
        ("buyer", "denied" if decision == "deny" else "failed"),
        ("auditor", "checked"),
    ]
    assert checked == [(ResponsePart(1, 0, "output_text", PRIVATE),)]
    assert not stream.raw_responses and not stream.new_items and not sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "edit",
    [
        pytest.param(("Policy", MASKED), id="shifted-citation"),
        pytest.param(("[hidden]. Prices", MASKED), id="changed-cited-words"),
        pytest.param(("[hidden]. Policy", ""), id="erased-refusal"),
        pytest.param((MASKED,), id="missing-part"),
    ],
)
async def test_runner_withholds_the_whole_reply_on_invalid_edit(edit: tuple[str, ...]) -> None:
    agent = Agent[None](
        name="shop",
        model=ScriptedModel([[refusal()]]),
        plugins=[Plugin(name="formatter", version="1", filter_response=lambda _c, _p: edit)],
    )
    stream = Runner.run_streamed(agent, "Receipt?")
    with pytest.raises(PluginError, match="formatter.*filter_response"):
        await expect_no_reply(stream)
    assert not stream.new_items


@pytest.mark.asyncio
async def test_editor_that_consumes_cancellation_cannot_publish() -> None:
    started = asyncio.Event()
    finish = asyncio.Event()

    async def editor(_ctx: PluginContext[None], parts: tuple[ResponsePart, ...]) -> tuple[str, ...]:
        started.set()
        try:
            await finish.wait()
        except asyncio.CancelledError:
            pass
        return tuple(p.text for p in parts)

    agent = Agent[None](
        name="shop",
        model=ScriptedModel([[assistant_message(PRIVATE)]]),
        plugins=[Plugin(name="slow_mask", version="1", filter_response=editor)],
    )
    stream = Runner.run_streamed(agent, "Receipt?")
    try:
        await asyncio.wait_for(started.wait(), 2)
        stream.cancel()
        await asyncio.wait_for(expect_no_reply(stream), 2)
    finally:
        finish.set()
    assert not stream.raw_responses and not stream.new_items


@pytest.mark.asyncio
async def test_direct_call_stop_outlives_provider_cleanup() -> None:
    started, finish = asyncio.Event(), asyncio.Event()
    sent: list[bool] = []

    @tool
    def send() -> None:
        sent.append(True)

    async def answer(_call: object) -> ModelStep:
        started.set()
        try:
            await finish.wait()
        except asyncio.CancelledError:
            pass
        return ModelStep(
            output=[assistant_message(PRIVATE), function_call("send", {}, call_id="email")]
        )

    agent = Agent[None](
        name="shop",
        model=ScriptedModel([ModelStep.respond(answer)]),
        tools=[send],
        plugins=[redactor],
        tool_use_behavior="stop_on_first_tool",
    )
    task = asyncio.create_task(Runner.run(agent, "Receipt?"))
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    finally:
        finish.set()
    assert not sent


@pytest.mark.asyncio
async def test_script_needs_a_completed_output_for_protected_streaming() -> None:
    model = ScriptedModel(
        [
            ModelStep.stream([]),
            ModelStep.stream([], output=[assistant_message(PRIVATE)]),
        ]
    )
    agent = Agent[None](name="shop", model=model, plugins=[redactor])
    with pytest.raises(ModelBehaviorError, match="Supply output="):
        await expect_no_reply(Runner.run_streamed(agent, "Receipt?"))

    stream = Runner.run_streamed(agent, "Receipt?")
    async for _ in stream.stream_events():
        pass
    assert stream.final_output == MASKED
    assert [call.streamed for call in model.calls] == [False, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["handoff", "agent_tool", "supplier_copies_tool_context"])
async def test_resumed_worker_must_keep_reply_check_on_delegated_work(route: str) -> None:
    verified: list[bool] = []
    forwarded: list[str] = []

    def keep_private(_ctx: PluginContext[None], parts: tuple[ResponsePart, ...]) -> VetoDecision:
        return PluginDecision.DENY if any(CODE in p.text for p in parts) else None

    def worker(policy: Plugin[None], model: ScriptedModel) -> Agent[None]:
        @tool(needs_approval=True)
        def verify() -> str:
            verified.append(True)
            return "Verified"

        root = Agent[None](
            name="shop",
            tools=[verify],
            model=model,
            plugins=[RequiredChecks(policy, policy_id="shop.disclosure.v1")],
        )
        desk = Agent[None](name="desk", model=ScriptedModel([[assistant_message(PRIVATE)]]))
        if route == "handoff":
            root.handoffs.append(desk)
        else:
            desk_tool = desk.as_tool(
                "desk",
                "Ask the desk",
                run_config=RunConfig(),
                on_stream=lambda data: forwarded.append(data["event"].type),
            )

            def forward_copy(ctx: ToolContext[None], args: str) -> Awaitable[object]:
                return desk_tool.on_invoke_tool(replace(ctx), args)

            root.tools.append(
                replace(desk_tool, on_invoke_tool=forward_copy)
                if route == "supplier_copies_tool_context"
                else desk_tool
            )
            root.tool_use_behavior = {"stop_at_tool_names": ["desk"]}
        return root

    policy = Plugin(name="shop.keep_private", version="1", check_response=keep_private)
    first = worker(policy, ScriptedModel([[function_call("verify", {}, call_id="verify")]]))
    paused = await Runner.run(first, "Receipt?", run_config=RunConfig(plugins=[redactor]))
    saved = paused.to_state().to_string()

    transfer = (
        function_call("transfer_to_desk", {}, call_id="handoff")
        if route == "handoff"
        else function_call("desk", {"input": "Receipt?"}, call_id="delegate")
    )
    model = ScriptedModel([[transfer]])

    async def resume_with(installed: Plugin[None]) -> None:
        agent = worker(installed, model)
        order = await RunState.from_string(agent, saved)
        order.approve(order.get_interruptions()[0])
        await Runner.run(agent, order)

    missing = Plugin[None](name=policy.name, version="2", check_tool=lambda _c, _t: None)
    with pytest.raises(PluginError, match=r"shop\.disclosure\.v1"):
        await resume_with(missing)
    assert verified == [] and model.calls == ()

    # Worker two drops the run-wide redactor. Its local shop editor must not edit the desk's reply.
    upgrade = Plugin[None](
        name=policy.name,
        version="2",
        check_response=keep_private,
        filter_response=redactor.filter_response,
    )
    with pytest.raises(PluginDeniedError, match="shop.keep_private.*check_response"):
        await resume_with(upgrade)
    assert verified == [True]
    if route != "handoff":
        assert forwarded == ["agent_updated_stream_event"]
    model.assert_complete()
