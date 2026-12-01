"""Read live thread notifications without changing the public Runner event types."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from dataclasses import asdict
from typing import Any

import pytest

from agents.models._codex_session import events as e

COUNTS = {
    "input_tokens": 17,
    "cached_input_tokens": 4,
    "cache_write_input_tokens": 2,
    "output_tokens": 9,
    "reasoning_output_tokens": 5,
    "total_tokens": 26,
}


def test_turn_and_item_identity() -> None:
    start = e.parse_event("turn/started", {"turn_id": "turn-1"})
    assert start == e.TurnStarted(turn_id="turn-1")
    assert start.api_type == "agent.session.turn.in_progress"
    raw = {"type": "agentMessage", "id": "m", "text": "Hi", "phase": "commentary"}
    added = e.parse_event("item/started", {"threadId": "thread", "turnId": "turn-1", "item": raw})
    done = e.parse_event("item/completed", {"item": raw})
    assert isinstance(added, e.ItemStarted) and isinstance(done, e.ItemCompleted)
    assert added.api_type == "agent.session.turn.item.added"
    assert done.api_type == "agent.session.turn.item.done"
    assert (
        added.item
        == done.item
        == e.MessageItem(id="m", raw=raw, role="assistant", text="Hi", phase="commentary")
    )
    user = e.parse_item(
        {
            "type": "userMessage",
            "content": [
                {"type": "text", "text": "one"},
                {"type": "image", "url": "fixture"},
                {"type": "text", "text": "two"},
            ],
        }
    )
    assert isinstance(user, e.MessageItem) and user.role == "user" and user.text == "onetwo"
    assert user.id is None and len(user.raw["content"]) == 3


@pytest.mark.parametrize(
    ("method", "kind", "api"),
    [
        ("item/agentMessage/delta", "text_delta", "agent.session.turn.output_text.delta"),
        (
            "item/reasoning/summaryTextDelta",
            "reasoning_summary_delta",
            "agent.session.turn.reasoning_summary_text.delta",
        ),
        ("item/commandExecution/outputDelta", "command_output_delta", None),
        ("item/plan/delta", "plan_delta", None),
    ],
)
def test_deltas(method: str, kind: str, api: str | None) -> None:
    event = e.parse_event(method, {"itemId": "a", "delta": "∆", "summaryIndex": 3})
    assert isinstance(
        event, (e.TextDelta, e.ReasoningSummaryDelta, e.CommandOutputDelta, e.PlanDelta)
    )
    assert (event.type, event.api_type, event.item_id, event.delta) == (kind, api, "a", "∆")
    if isinstance(event, e.ReasoningSummaryDelta):
        assert event.summary_index == 3


@pytest.mark.parametrize(
    ("raw", "name", "call", "args"),
    [
        (
            {
                "type": "function_call",
                "call_id": "f",
                "name": "echo",
                "namespace": "ns",
                "arguments": '{"v":1}',
            },
            "echo",
            "f",
            {"v": 1},
        ),
        ({"type": "function_call", "name": "echo", "arguments": {"v": 2}}, "echo", None, {"v": 2}),
        ({"type": "function_call", "name": "echo", "arguments": "{"}, "echo", None, "{"),
        ({"type": "function_call", "name": "echo", "arguments": "[1, 2]"}, "echo", None, "[1, 2]"),
        (
            {"type": "custom_tool_call", "name": "patch", "input": '{"literal":true}'},
            "patch",
            None,
            '{"literal":true}',
        ),
        (
            {"type": "local_shell_call", "id": "legacy", "action": {"command": ["pwd"]}},
            "local_shell",
            "legacy",
            {"command": ["pwd"]},
        ),
        ({"type": "tool_search_call", "arguments": [1]}, "tool_search", None, "[1]"),
    ],
)
def test_tool_calls(raw: dict[str, Any], name: str, call: str | None, args: Any) -> None:
    event = e.parse_event("tool/item", {"item": raw})
    assert isinstance(event, e.ItemCompleted) and isinstance(event.item, e.ToolCallItem)
    item = event.item
    assert (item.name, item.call_id, item.namespace, item.arguments) == (
        name,
        call,
        raw.get("namespace"),
        args,
    )
    assert item.raw == raw and item.id == raw.get("id")


@pytest.mark.parametrize(
    ("kind", "output", "expected", "success"),
    [
        ("function_call_output", "text", "text", False),
        ("function_call_output", [{"type": "input_text", "text": "one"}], "one", True),
        ("custom_tool_call_output", [{"type": "inputText", "text": ""}], "", None),
        (
            "custom_tool_call_output",
            [{"type": "input_image", "image_url": "ref"}],
            [{"type": "input_image", "image_url": "ref"}],
            True,
        ),
        (
            "function_call_output",
            [{"type": "input_text", "text": "a"}, {"type": "input_text", "text": "b"}],
            [{"type": "input_text", "text": "a"}, {"type": "input_text", "text": "b"}],
            None,
        ),
    ],
)
def test_tool_outputs(kind: str, output: Any, expected: Any, success: bool | None) -> None:
    raw = {"type": kind, "id": "i", "call_id": "c", "output": output}
    event = e.parse_event("tool/item", {"item": raw, "success": success})
    assert isinstance(event, e.ItemCompleted)
    assert event.item == e.ToolCallOutputItem(
        id="i", raw=raw, call_id="c", output=expected, success=success
    )


def test_native_side_effect_items() -> None:
    raw = {
        "type": "commandExecution",
        "id": "cmd",
        "command": "pwd",
        "cwd": "/work",
        "status": "inProgress",
        "aggregatedOutput": None,
        "exitCode": None,
        "durationMs": None,
        "processId": "pty",
    }
    assert e.parse_item(raw) == e.CommandExecutionItem(
        id="cmd",
        raw=raw,
        command="pwd",
        cwd="/work",
        status="in_progress",
        output=None,
        exit_code=None,
        duration_ms=None,
        process_id="pty",
    )
    raw = dict(raw, status="completed", aggregatedOutput="/work", exitCode=0, durationMs=0)
    item = e.parse_item(raw)
    assert isinstance(item, e.CommandExecutionItem)
    assert (item.output, item.exit_code, item.duration_ms) == ("/work", 0, 0)
    files = {
        "type": "fileChange",
        "status": "declined",
        "changes": [
            {"path": "a", "kind": {"type": "add"}, "diff": "+a"},
            {"path": "b", "kind": {"type": "update", "move_path": "c"}, "diff": "-b\n+c"},
            {"path": "d", "kind": {"type": "delete"}, "diff": "-d"},
        ],
    }
    assert e.parse_item(files) == e.FileChangeItem(
        id=None,
        raw=files,
        status="declined",
        changes=[
            e.FileChange(path="a", kind="add", diff="+a"),
            e.FileChange(path="b", kind="update", move_path="c", diff="-b\n+c"),
            e.FileChange(path="d", kind="delete", diff="-d"),
        ],
    )


def test_remaining_items_and_unknown_payload() -> None:
    search = {"type": "webSearch", "query": "weather", "action": {"type": "search"}, "results": []}
    assert e.parse_item(search) == e.WebSearchItem(
        id=None, raw=search, query="weather", action={"type": "search"}, results=[]
    )
    for raw, cls, attrs in [
        (
            {"type": "reasoning", "summary": ["a", "b"], "content": ["opaque"]},
            e.ReasoningItem,
            {"summary": ["a", "b"]},
        ),
        ({"type": "plan", "text": "plan"}, e.PlanItem, {"text": "plan"}),
        ({"type": "imageView", "path": "a.png"}, e.ImageViewItem, {"path": "a.png"}),
        ({"type": "contextCompaction"}, e.ContextCompactionItem, {}),
        ({"type": "future", "data": "opaque"}, e.UnknownItem, {}),
    ]:
        item = e.parse_item({**raw, "id": "i"})
        assert isinstance(item, cls) and item.id == "i" and item.raw == {**raw, "id": "i"}
        assert "opaque" not in repr(item)
        assert all(getattr(item, k) == v for k, v in attrs.items())
    for status in ("completed", "failed"):
        tools = [{"name": "example"}]
        raw = {"type": "tool_search_output", "call_id": "s", "tools": tools, "status": status}
        assert e.parse_item(raw) == e.ToolCallOutputItem(
            id=None, raw=raw, call_id="s", output=tools, success=status == "completed"
        )


def test_hook_guardian_warning_and_retry() -> None:
    data = {"thread_id": "child", "turn_id": None, "run": {"id": "h", "extra": 1}}
    assert e.parse_event("hook/started", data) == e.HookStarted(
        thread_id="child", turn_id=None, run=data["run"]
    )
    assert e.parse_event("hook/completed", data) == e.HookCompleted(
        thread_id="child", turn_id=None, run=data["run"]
    )
    review = e.parse_event(
        "guardian/assessment", {"thread_id": "child", "assessment": {"decision": "deny"}}
    )
    assert review == e.GuardianAssessment(thread_id="child", assessment={"decision": "deny"})
    assert e.parse_event("turn/warning", {"message": "slow"}) == e.RunWarning(message="slow")
    retry = e.parse_event(
        "turn/retrying",
        {
            "message": "retry",
            "codex_error_info": {"busy": {"delay": 1}},
            "additional_details": "soon",
        },
    )
    assert retry == e.RunRetrying(message="retry", code="busy", additional_details="soon")
    with pytest.raises(e.EngineError):
        e.parse_event("callback/request", {})


def test_usage_preserves_missing_and_zero() -> None:
    def response(name: str, counts: dict[str, int] | None) -> e.ResponseUsage:
        event = e.parse_event("response/completed", {"response_id": name, "token_usage": counts})
        assert isinstance(event, e.ResponseCompleted) and event.api_type is None
        assert event.response.response_id == name
        return event.response

    a = response("a", COUNTS)
    b = response("b", COUNTS)
    zero = response("zero", dict.fromkeys(COUNTS, 0))
    missing = response("missing", None)
    total = e.Usage(responses=[a, b]).turn
    assert total is not None and asdict(total) == {k: 2 * v for k, v in COUNTS.items()}
    assert e.Usage(responses=[zero]).turn == zero.tokens and zero.tokens is not None
    assert e.Usage(responses=[a, missing]).turn is None
    assert e.Usage(responses=[]).turn is None


def test_state_and_result_continuity() -> None:
    old = {"version": 1, "thread_id": "root", "items": [{"type": "future", "text": "café"}]}
    state = e.ConversationState.from_json(json.dumps(old).encode())
    assert state.session_id == state.thread_id == "root" and state.codex_revision is None
    assert json.loads(state.to_json()) == old
    data = {
        "turn_id": "t",
        "final_output": "done",
        "thread_usage": COUNTS,
        "model_context_window": 8192,
        "state": dict(old, thread_id="replacement", session_id="root", codex_revision="revision"),
    }
    items = [e.parse_item({"type": "plan", "text": "first"}), e.parse_item({"type": "future"})]
    samples = [e.ResponseUsage(response_id="r", tokens=None)]
    result = e.parse_result(data, new_items=items, responses=samples)
    assert (
        isinstance(result, e.TurnResult)
        and result.type == "result"
        and result.api_type == "agent.session.turn.completed"
    )
    assert (
        result.items == result.new_items == items
        and result.output_text == result.final_output == "done"
    )
    assert (
        result.session_id == "root"
        and result.state.thread_id == "replacement"
        and result.state.codex_revision == "revision"
    )
    assert result.usage.thread == e.TokenUsage(**COUNTS) and result.usage.responses == samples
    assert result.usage.turn is None and result.usage.model_context_window == 8192
    assert "café" not in repr(result)
    no_output = e.parse_result(
        {"turn_id": "t", "state": old, "thread_usage": None, "model_context_window": None},
        new_items=[],
        responses=[],
    )
    assert no_output.final_output is None and no_output.usage.thread is None
    for invalid in (
        {"thread_id": 1},
        {"session_id": 1},
        {"version": True},
        {"items": {}},
        {"codex_revision": None},
    ):
        with pytest.raises(ValueError, match="Invalid conversation state"):
            e.ConversationState.from_json(json.dumps({**old, **invalid}))


def test_typed_errors() -> None:
    for info, code, details in [
        (None, "run_failed", {}),
        ("blocked", "blocked", {}),
        ({"rate": {"seconds": 1}}, "rate", {"seconds": 1}),
    ]:
        err = e.parse_error({"message": "failed", "data": info})
        assert isinstance(err, e.RunError) and isinstance(err, e.EngineError)
        assert (str(err), err.code, err.details) == ("failed", code, details)
        assert err.turn_id is None and err.new_items == [] and err.usage == e.Usage(responses=[])
    failure = e.ToolError("tool failed", tool_name="echo", call_id="c")
    assert (failure.code, failure.tool_name, failure.call_id) == ("tool_error", "echo", "c")


@pytest.mark.asyncio
async def test_partial_drain_and_close() -> None:
    closed = []
    result = e.RunResult(
        turn_id="t",
        final_output=None,
        new_items=[],
        usage=e.Usage(responses=[]),
        state=e.ConversationState(thread_id="root"),
    )

    async def events() -> AsyncGenerator[e.RunEvent, None]:
        try:
            yield e.TurnStarted(turn_id="t")
            yield result
        finally:
            closed.append(True)

    async with e.TurnStream(events()) as stream:
        assert isinstance(await anext(stream), e.TurnStarted)
        assert await stream.get_final_result() is result
        assert await stream.get_final_result() is result
    assert closed == [True]
    async with e.TurnStream(events()) as stream:
        await anext(stream)
    assert closed == [True, True]
    with pytest.raises(e.EngineError, match="before the result"):
        await stream.get_final_result()


@pytest.mark.asyncio
async def test_late_failure_is_not_a_result() -> None:
    async def failing() -> AsyncGenerator[e.RunEvent, None]:
        yielded = e.parse_event("turn/started", {"turn_id": "t"})
        yield yielded
        raise e.parse_error({"message": "turn stopped", "data": "interrupted"})

    async with e.TurnStream(failing()) as stream:
        await anext(stream)
        with pytest.raises(e.RunError, match="turn stopped") as failure:
            await stream.get_final_result()
        assert failure.value.code == "interrupted"
