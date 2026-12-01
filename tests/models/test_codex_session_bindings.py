"""Exercise the application boundary independently of native thread delivery."""

from __future__ import annotations

import asyncio
import json
import threading
from copy import deepcopy
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

import pytest
from openai.types.shared import Reasoning

from agents import Agent, ModelSettings, UserError, WebSearchTool, function_tool
from agents.models._codex_executor import Sandbox
from agents.models._codex_session import Session
from agents.models._codex_session.bindings import ApprovalRequest, bind
from agents.models._codex_session.events import RunError, ToolError
from agents.models.codex import CodexProvider
from agents.tool_context import ToolContext
from agents.tool_guardrails import ToolGuardrailFunctionOutput, ToolInputGuardrail


def request(kind="function_tool", *, thread="root", details=None):
    return {
        "kind": kind,
        "thread_id": thread,
        "turn_id": "turn",
        "call_id": "same",
        "details": details
        if details is not None
        else {"tool": "record", "arguments": {"value": 4}},
    }


def answer(text, *, success=True):
    return {"success": success, "contentItems": [{"type": "inputText", "text": text}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["command", "patch", "permissions"])
async def test_approval_receives_complete_native_request(kind):
    seen = []
    caller = threading.get_ident()

    def approve(req):
        seen.append((req, threading.get_ident()))
        return True

    params = request(kind, details={"extra": {"nested": ["original"]}, "approval_id": "different"})
    agent = Agent(name="test")
    provider = CodexProvider()
    app = bind(agent, provider, approval_handler=approve)
    assert app.settings["_live_session"]["approval_policy"] == "on-request"
    assert await app.respond(params) is True
    assert seen == [(ApprovalRequest(**params), seen[0][1])]
    assert seen[0][1] != caller
    assert await bind(agent, provider).respond(params) is False


@pytest.mark.asyncio
async def test_sdk_function_policy_and_exact_approved_arguments():
    seen: list[tuple[Any, ...]] = []

    async def policy(ctx, args, call_id):
        seen.append(("policy", ctx.context, deepcopy(args), call_id))
        args["value"] = 99
        return True

    @function_tool(needs_approval=policy)
    def record(ctx: ToolContext[None], value: int) -> dict[str, int]:
        assert ctx.agent is not None
        seen.append(("effect", ctx.tool_call_id, ctx.tool_name, ctx.agent.name, value))
        return {"value": value}

    async def approve(req):
        seen.append(("approve", req.kind, req.thread_id, req.details["arguments"]["value"]))
        req.details["arguments"]["value"] = 88
        return req.thread_id == "root"

    app = bind(
        Agent(name="actor", tools=[record]),
        CodexProvider(),
        approval_handler=approve,
        subagents=True,
    )
    assert app.tools[0]["inputSchema"] == record.params_json_schema
    assert await app.respond(request(thread="child")) == answer(
        "Rejected by application", success=False
    )
    assert await app.respond(request()) == answer('{"value":4}')
    assert seen == [
        ("policy", None, {"value": 4}, "same"),
        ("approve", "function_tool", "child", 4),
        ("policy", None, {"value": 4}, "same"),
        ("approve", "function_tool", "root", 4),
        ("effect", "same", "record", "actor", 4),
    ]


@pytest.mark.asyncio
async def test_refusal_unknown_and_invalid_decisions_cannot_invoke():
    effects = []

    @function_tool(needs_approval=True)
    def record(value: int):
        effects.append(value)
        return "called"

    agent = Agent(name="test", tools=[record])
    provider = CodexProvider()
    app = bind(agent, provider)
    assert await app.respond(request()) == answer("Rejected by application", success=False)
    for params in [
        request(details={"tool": "unknown", "arguments": {}}),
        request(details={"tool": "record", "namespace": "other", "arguments": {"value": 4}}),
        request("other"),
    ]:
        with pytest.raises(RunError):
            await app.respond(params)

    async def bad(_):
        return 1

    invalid = bind(agent, provider, approval_handler=bad)
    with pytest.raises(RunError) as error:
        await invalid.respond(request())
    assert error.value.code == "approval_error"
    assert effects == []


@pytest.mark.asyncio
async def test_cancelled_approval_cannot_start_tool_even_if_handler_returns_true():
    entered = asyncio.Event()
    effects = []

    @function_tool(needs_approval=True)
    def record(value: int):
        effects.append(value)

    async def approve(_):
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            return True

    app = bind(Agent(name="test", tools=[record]), CodexProvider(), approval_handler=approve)
    task = asyncio.create_task(app.respond(request()))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert effects == []
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_thread_order_and_independent_sibling():
    entered = asyncio.Event()
    release = asyncio.Event()
    effects = []

    @function_tool
    async def record(value: int):
        effects.append(value)
        if value == 1:
            entered.set()
            await release.wait()
        return str(value)

    app = bind(Agent(name="test", tools=[record]), CodexProvider(), subagents=True)

    def call(value, thread="root"):
        return app.respond(
            request(thread=thread, details={"tool": "record", "arguments": {"value": value}})
        )

    tasks = [asyncio.create_task(call(1))]
    try:
        await asyncio.wait_for(entered.wait(), 5)
        tasks.append(asyncio.create_task(call(2)))
        assert await asyncio.wait_for(call(3, "sibling"), 5) == answer("3")
        assert effects == [1, 3]
        release.set()
        assert await asyncio.gather(*tasks) == [answer("1"), answer("2")]
        assert effects == [1, 3, 2]
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_disabled_tools_and_runner_only_settings_are_closed_before_work():
    effects = []

    @function_tool(is_enabled=False)
    def record(value: int):
        effects.append(value)

    provider = CodexProvider()
    agent = Agent(name="test", tools=[record])
    app = bind(agent, provider)
    assert app.tools == []
    with pytest.raises(RunError):
        await app.respond(request())

    def unexpected(*_):
        pytest.fail("Runner-only callback executed during binding")

    record.is_enabled = unexpected
    with pytest.raises(UserError, match="Runner"):
        bind(agent, provider)
    record.is_enabled = True
    record.tool_input_guardrails = [
        ToolInputGuardrail(lambda _: ToolGuardrailFunctionOutput.allow())
    ]
    with pytest.raises(UserError, match="Runner"):
        bind(agent, provider)
    for other in (
        Agent(name="test", instructions=unexpected),
        Agent(name="test", handoffs=[Agent(name="peer")]),
        Agent(name="test", model_settings=ModelSettings(timeout=1)),
    ):
        with pytest.raises(UserError, match="Runner"):
            bind(other, provider)
    assert effects == []


@pytest.mark.asyncio
async def test_saved_bindings_require_current_handlers_and_executor():
    effects = []

    @function_tool(needs_approval=True)
    def record(value: int):
        effects.append("old")
        return str(value)

    agent = Agent(name="test", instructions="old instructions", tools=[record])
    box = {
        "id": "remote",
        "url": "wss://example.invalid/old",
        "cwd": "/remote/project",
        "token": "old-token",
    }
    hooks = [{"event": "PreToolUse", "matcher": "example", "command": "old-command", "timeout": 3}]
    app = bind(
        agent,
        CodexProvider(api_key="old-key"),
        environment={"sandbox": box},
        approval_handler=lambda _: True,
        hooks=hooks,
    )
    assert app.settings["_live_session"]["hooks"] == {
        "PreToolUse": [
            {
                "matcher": "example",
                "hooks": [{"type": "command", "command": "old-command", "timeout": 3}],
            }
        ]
    }
    assert app.settings["_live_session"]["environment"] == {"sandbox": box}
    encoded = json.dumps(app.saved)
    assert all(
        secret not in encoded and secret not in repr(app)
        for secret in ("old-token", "old-key", "old-command", box["url"])
    )
    state = {"sdk_settings": json.loads(encoded)}
    provider = CodexProvider(api_key="new-key")
    with pytest.raises(RunError, match="sandbox 'remote'") as unavailable:
        bind(agent, provider, state=state)
    assert unavailable.value.code == "sandbox_unavailable"
    assert unavailable.value.details == {"sandbox_id": "remote", "workspace_directory": box["cwd"]}
    assert all(secret not in str(unavailable.value) for secret in (box["url"], box["token"]))
    replacement = {"sandbox": dict(box, url="wss://example.invalid/new", token="new-token")}
    with pytest.raises(RunError, match="approval_handler"):
        bind(agent, provider, state=state, environment=replacement)
    with pytest.raises(RunError, match="hooks"):
        bind(agent, provider, state=state, environment=replacement, approval_handler=lambda _: True)
    new_hooks = [{"event": "Stop", "command": "current-command"}]
    with pytest.raises(RunError, match="record"):
        bind(
            None,
            provider,
            state=state,
            environment=replacement,
            approval_handler=lambda _: True,
            hooks=new_hooks,
        )

    @function_tool(name_override="record", needs_approval=True)
    async def current(value: int):
        effects.append("new")
        return str(value)

    fresh = bind(
        Agent(name="new", instructions="new instructions", tools=[current]),
        provider,
        state=state,
        environment=replacement,
        approval_handler=lambda _: True,
        hooks=new_hooks,
    )
    assert fresh.instructions == "new instructions"
    assert fresh.settings["_live_session"]["environment"] == replacement
    assert "old-command" not in json.dumps(fresh.settings)
    assert await fresh.respond(request()) == answer("4")
    assert effects == ["new"]


@pytest.mark.parametrize(
    ("cwd", "url"),
    [
        (PurePosixPath("/remote dir/link/../project"), "ws://127.0.0.1:8765"),
        (PureWindowsPath(r"C:\remote dir\project"), "wss://example.invalid/exec"),
        (PureWindowsPath(r"\\server\share\remote dir"), "wss://example.invalid/sandboxes/box"),
    ],
)
def test_executor_binding_keeps_remote_path_and_current_connection(cwd, url):
    agent = Agent(name="test")
    provider = CodexProvider()
    box = Sandbox(id="box", url=url, cwd=cwd, token="private-token")
    app = bind(agent, provider, environment=box)
    wire = {"id": "box", "url": url, "cwd": str(cwd), "token": box.token}
    assert app.settings["_live_session"]["environment"] == {"sandbox": wire}
    assert app.saved["workspace_directory"] == str(cwd)
    assert app.saved["sandbox_id"] == "box"
    saved = json.dumps(app.saved)
    for secret in (box.token, url):
        assert secret not in saved and secret not in repr(app) and secret not in repr(box)
    state = {"sdk_settings": json.loads(saved)}
    current = dict(wire, token="fresh-token", url="wss://example.invalid/new")
    fresh = bind(None, provider, state=state, environment={"sandbox": current})
    assert fresh.settings["_live_session"]["environment"] == {"sandbox": current}
    assert fresh.saved == app.saved


@pytest.mark.parametrize(
    "change",
    [
        {"url": "ws://example.invalid/exec"},
        {"url": "wss://user:private-token@example.invalid"},
        {"url": "wss://example.invalid:private-token"},
        {"token": "private-token\r\ninvalid"},
        {"id": "local"},
        {"cwd": "relative"},
    ],
)
def test_unsafe_wire_executor_is_refused_without_disclosing_credentials(change):
    wire = {"id": "box", "url": "wss://example.invalid", "cwd": "/remote", "token": "private-token"}
    wire.update(change)
    with pytest.raises(ValueError) as error:
        bind(Agent(name="test"), CodexProvider(), environment={"sandbox": wire})
    assert "private-token" not in str(error.value)
    assert error.value.__context__ is None


def test_passive_settings_and_environment_round_trip(tmp_path):
    provider = CodexProvider(cwd=tmp_path)
    agent = Agent(
        name="test",
        instructions="saved instructions",
        model_settings=ModelSettings(
            reasoning=Reasoning(effort="low", summary="concise"),
            verbosity="low",
            prompt_cache_key="prefix",
        ),
    )
    for env in (..., None, {"workspace": str(tmp_path)}):
        original = bind(agent, provider, environment=env)
        state = json.loads(json.dumps({"sdk_settings": original.saved}))
        resumed = bind(
            None, provider, state=state, environment=env if isinstance(env, dict) else ...
        )
        assert resumed.instructions == original.instructions
        assert resumed.settings == original.settings
        assert "_thread_state" not in resumed.settings
        assert resumed.settings["_live_session"].get("environment", ...) == env
        assert resumed.settings["reasoning_effort"] == "low"
        assert resumed.settings["reasoning_summary"] == "concise"
    automatic = bind(None, provider, state=state)
    assert "environment" not in automatic.settings["_live_session"]
    state["sdk_settings"]["workspace_directory"] = str(tmp_path / "untrusted")
    with pytest.raises(RunError, match="workspace"):
        bind(None, provider, state=state)


def test_saved_workspace_requires_current_choice_and_preserves_provider(tmp_path):
    source = tmp_path / "source"
    current = tmp_path / "current"
    agent = Agent(name="test", model="fixture")
    app = bind(agent, CodexProvider(cwd=source), environment={"workspace": source})
    state = {"sdk_settings": json.loads(json.dumps(app.saved))}
    matching = bind(None, CodexProvider(cwd=source), state=state)
    assert "environment" not in matching.settings["_live_session"]
    with pytest.raises(RunError, match="workspace"):
        bind(None, CodexProvider(cwd=current), state=state)
    moved = bind(None, CodexProvider(cwd=current), state=state, environment={"workspace": current})
    assert moved.settings["_live_session"]["environment"] == {"workspace": str(current.resolve())}


@pytest.mark.asyncio
async def test_session_can_explicitly_disable_saved_guardian(monkeypatch, mocker):
    from .test_codex_live_session import Runtime, Store

    runtime = Runtime()
    start = mocker.spy(runtime, "start_thread")
    monkeypatch.setattr(CodexProvider, "_native_manager", lambda _: runtime)
    store = Store()
    provider = CodexProvider()
    async with Session(Agent(name="test"), provider, store=store, guardian=True) as original:
        key = original.id
    before = store.rows[key]
    with pytest.raises(RunError, match="guardian"):
        async with Session(None, provider, store=store, session_id=key):
            pytest.fail("Opened without a current guardian choice")
    assert store.rows[key] == before
    assert start.call_count == 1
    async with Session(None, provider, store=store, session_id=key, guardian=False):
        current = json.loads(start.call_args.args[2])["_live_session"]
        assert current["guardian"] is False
        assert current["approval_policy"] == "never"


def test_saved_data_cannot_install_code_or_turn_on_permissions():
    provider = CodexProvider()
    app = bind(
        Agent(name="test"),
        provider,
        environment=None,
        guardian=True,
        subagents=True,
        approval_policy="untrusted",
    )
    assert app.settings["_live_session"] == {
        "environment": None,
        "guardian": True,
        "subagents": True,
        "approval_policy": "untrusted",
        "hooks": {},
    }
    old = app.saved
    old["agent"]["hooks"] = [{"event": "SessionStart", "command": "from-disk"}]
    old["agent"]["approval_handler"] = "from-disk"
    old["agent"]["environment"] = {"workspace": "/from-disk"}
    with pytest.raises(RunError, match="guardian"):
        bind(None, provider, state={"sdk_settings": old})
    resumed = bind(
        None,
        provider,
        state={"sdk_settings": old},
        guardian=False,
        subagents=False,
        approval_policy="on-request",
    )
    assert resumed.settings["_live_session"] == {
        "environment": None,
        "guardian": False,
        "subagents": False,
        "approval_policy": "on-request",
        "hooks": {},
    }
    assert "from-disk" not in json.dumps(resumed.saved)


def test_web_search_and_explicit_hooks():
    agent = Agent(name="test", tools=[WebSearchTool(external_web_access=False)])
    provider = CodexProvider()
    config = {
        "Stop": [
            {"matcher": None, "hooks": [{"type": "command", "command": "current", "timeout": 2}]}
        ]
    }
    app = bind(agent, provider, hooks=config)
    assert app.settings["web_search"]["external_web_access"] is False
    assert app.settings["_live_session"]["hooks"] == config
    assert app.tools == []
    with pytest.raises(RunError, match="web search"):
        bind(None, provider, state={"sdk_settings": app.saved}, hooks=config)
    with pytest.raises(ValueError, match="timeout"):
        bind(agent, provider, hooks=[{"event": "Stop", "command": "current", "timeout": 0}])


def test_implicit_model_settings_follow_the_current_codex_provider():
    provider = CodexProvider()
    implicit = bind(Agent(name="test"), provider)
    assert implicit.settings["reasoning_effort"] is None
    assert implicit.settings["verbosity"] is None
    agent = Agent(name="test", model=provider.get_model(None))
    assert bind(agent, provider).settings == implicit.settings
    with pytest.raises(UserError, match="same CodexProvider"):
        bind(agent, CodexProvider())


@pytest.mark.asyncio
async def test_tool_changed_during_approval_cannot_run():
    effects = []

    @function_tool(needs_approval=True)
    def record(value: int):
        effects.append(value)

    async def approve(_):
        record.is_enabled = False
        return True

    app = bind(Agent(name="test", tools=[record]), CodexProvider(), approval_handler=approve)
    with pytest.raises(RunError, match="unavailable"):
        await app.respond(request())
    assert effects == []


@pytest.mark.asyncio
async def test_sdk_coercion_requires_approval_and_tool_errors_remain_errors():
    effects: list[str | int] = []

    def policy(*_):
        effects.append("policy")
        return False

    @function_tool(needs_approval=policy, failure_error_function=None)
    async def record(value: int):
        effects.append(value)
        raise ValueError("tool failure")

    agent = Agent(name="test", tools=[record])
    provider = CodexProvider()
    app = bind(agent, provider)
    coerced = request(details={"tool": "record", "arguments": {"value": "4"}})
    assert await app.respond(coerced) == answer("Rejected by application", success=False)
    assert effects == []
    with pytest.raises(ToolError) as error:
        await app.respond(request())
    assert error.value.code == "tool_error"
    assert (error.value.tool_name, error.value.call_id) == ("record", "same")
    assert isinstance(error.value.__cause__, ValueError)
    assert "tool failure" not in str(error.value)
    assert effects == ["policy", 4]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_session_preserves_tool_failure_through_settlement(monkeypatch, streaming):
    from .test_codex_live_session import Runtime, Store

    runtime = Runtime()
    monkeypatch.setattr(CodexProvider, "_native_manager", lambda _: runtime)
    effects = []
    cause = ValueError("private tool detail")

    @function_tool(failure_error_function=None)
    def record(value: int):
        effects.append(value)
        raise cause

    store = Store()
    async with Session(Agent(name="test", tools=[record]), CodexProvider(), store=store) as session:
        previous = session.snapshot()
        thread = runtime.threads[0]
        interrupt = thread.interrupt

        async def settle():
            thread.emit("item/completed", item={"type": "agentMessage", "id": "m", "text": "done"})
            thread.emit(
                "response/completed",
                response_id="response",
                token_usage={
                    "input_tokens": 17,
                    "cached_input_tokens": 4,
                    "cache_write_input_tokens": 2,
                    "output_tokens": 9,
                    "reasoning_output_tokens": 5,
                    "total_tokens": 26,
                },
            )
            await interrupt()

        monkeypatch.setattr(thread, "interrupt", settle)

        async def run():
            if streaming:
                async with session.stream("call") as stream:
                    async for _ in stream:
                        pass
            else:
                await session.run("call")

        task = asyncio.create_task(run())
        await asyncio.wait_for(thread.submitting.wait(), 2)
        params = request()
        params["turn_id"] = thread.turn_id
        thread.events.put_nowait(
            {"method": "callback/request", "id": "transport-key", "params": params}
        )
        with pytest.raises(ToolError) as failed:
            await asyncio.wait_for(task, 2)
        error = failed.value
        assert (error.tool_name, error.call_id, error.turn_id) == ("record", "same", thread.turn_id)
        assert error.__cause__ is cause
        assert "private tool detail" not in str(error)
        assert [item.id for item in error.new_items] == ["m"]
        assert [response.response_id for response in error.usage.responses] == ["response"]
        assert error.usage.turn is not None and error.usage.turn.total_tokens == 26
        assert effects == [4]
        assert thread.answers == []
        assert thread.interrupts == thread.closed == 1
        assert session.snapshot() == json.loads(store.rows[session.id])["state"] == previous


@pytest.mark.asyncio
async def test_default_failure_formatter_still_returns_sdk_tool_output():
    @function_tool
    def record(value: int):
        raise ValueError("private tool detail")

    app = bind(Agent(name="test", tools=[record]), CodexProvider())
    assert await app.respond(request()) == answer("An error occurred while running the tool.")


@pytest.mark.asyncio
async def test_sdk_timeout_waits_for_the_cancelled_tool():
    effects = []

    @function_tool(timeout=0.05, timeout_error_function=lambda *_: "timed out")
    async def record(value: int):
        try:
            effects.append(("start", value))
            await asyncio.Future()
        finally:
            effects.append(("settled", value))

    app = bind(Agent(name="test", tools=[record]), CodexProvider())
    assert await app.respond(request()) == answer("timed out")
    assert effects == [("start", 4), ("settled", 4)]
