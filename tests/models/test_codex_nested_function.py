"""A Python function called from a foreground script stays under Runner control."""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace

import pytest
from openai.types.shared import Reasoning

from agents import (
    Agent,
    MaxTurnsExceeded,
    ModelSettings,
    RunConfig,
    RunHooks,
    Runner,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailTripwireTriggered,
    UserError,
    function_tool,
)
from agents.memory.resumable_session import ResumableSession
from agents.models.codex import CodexProvider
from agents.tool import ToolOutputImage
from agents.tool_guardrails import tool_input_guardrail, tool_output_guardrail
from tests.memory.test_resumable_session import MemoryStore

from .test_codex_mutable_tool_hooks import (
    _model_endpoint,
    codex_fixture,
    final_message,
    model_endpoint as model_endpoint,
    session_ids as session_ids,
)
from .test_codex_sandbox import cli as cli, provider_for


def script():
    return {
        "type": "custom_tool_call",
        "name": "exec",
        "call_id": "script",
        "input": (
            'const a = await tools.welcome({name:"first"}); '
            'const b = await tools.welcome({name:"second"}); '
            'text("finished:" + JSON.stringify([a, b]))'
        ),
    }


async def run(agent, config, streamed, value="Run the script.", **kwargs):
    if streamed:
        result = Runner.run_streamed(agent, value, run_config=config, **kwargs)
        async for _ in result.stream_events():
            pass
        return result
    return await Runner.run(agent, value, run_config=config, **kwargs)


@pytest.fixture
def other_endpoint():
    yield from _model_endpoint([])


def configure_script(home, port, *, code_mode=True, sandbox_mode="read-only"):
    (home / "config.toml").write_text(
        'model_provider = "fixture"\n'
        f'sandbox_mode = "{sandbox_mode}"\n'
        '[model_providers.fixture]\nname = "fixture"\n'
        f'base_url = "http://127.0.0.1:{port}/v1"\n'
        'wire_api = "responses"\nrequires_openai_auth = true\nsupports_websockets = false\n'
        f"[features]\ncode_mode = {str(code_mode).lower()}\n"
    )


@pytest.fixture
def script_home(tmp_path, model_endpoint, monkeypatch):
    pytest.importorskip("agents.models._codex_native")
    home = tmp_path / "codex"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    configure_script(home, model_endpoint[0])
    return home


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("change", ["provider", "feature", "permissions", "display"])
async def test_parked_script_rechecks_configuration_before_returning_result(
    tmp_path, model_endpoint, other_endpoint, script_home, streamed, change
):
    port, requests, items = model_endpoint
    other_port, other_requests, other_items = other_endpoint
    calls = []

    @function_tool
    async def welcome(name: str) -> str:
        calls.append(name)
        if name == "first":
            if change == "provider":
                configure_script(script_home, other_port)
            elif change == "feature":
                configure_script(script_home, port, code_mode=False)
            elif change == "permissions":
                configure_script(script_home, port, sandbox_mode="workspace-write")
            else:
                with (script_home / "config.toml").open("a") as config_file:
                    config_file.write("[tui]\nanimations = false\n")
        return "function-result"

    agent = Agent(name="test", tools=[welcome])
    items.extend([script(), final_message()])
    other_items.append(final_message())
    async with aclosing(CodexProvider(cwd=tmp_path, api_key="synthetic-fixture-key")) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        if change == "display":
            result = await run(agent, config, streamed)
            assert result.final_output == "done" and calls == ["first", "second"]
            assert len(requests) == 2 and not other_requests
            assert 'finished:["function-result","function-result"]' in str(requests[1]["input"])
            return
        with pytest.raises(RuntimeError, match="configuration changed"):
            await run(agent, config, streamed)
        assert calls == ["first"]
        assert len(requests) == 1 and not other_requests

    async with aclosing(CodexProvider(cwd=tmp_path, api_key="synthetic-fixture-key")) as fresh:
        result = await run(agent, RunConfig(model_provider=fresh, tracing_disabled=True), streamed)
    assert result.final_output == "done"
    assert (len(requests), len(other_requests)) == ((1, 1) if change == "provider" else (2, 0))


async def _run_parked_change(
    tmp_path, model_endpoint, streamed, update, *, changed, instructions=None, model_settings=None
):
    _, requests, items = model_endpoint
    calls = []

    @function_tool
    async def welcome(name: str) -> str:
        calls.append(name)
        if name == "first":
            update()
        return "function-result"

    agent = Agent(name="test", instructions=instructions, tools=[welcome])
    if model_settings is not None:
        agent.model_settings = model_settings
    items.extend([script(), final_message()])
    async with aclosing(CodexProvider(cwd=tmp_path, api_key="synthetic-fixture-key")) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        if not changed:
            result = await run(agent, config, streamed)
            assert result.final_output == "done" and calls == ["first", "second"]
            assert len(requests) == 2
            return requests
        with pytest.raises(RuntimeError, match="configuration changed"):
            await run(agent, config, streamed)
        assert calls == ["first"] and len(requests) == 1

    async with aclosing(CodexProvider(cwd=tmp_path, api_key="synthetic-fixture-key")) as fresh:
        result = await run(agent, RunConfig(model_provider=fresh, tracing_disabled=True), streamed)
    assert result.final_output == "done" and len(requests) == 2
    return requests


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "option, before, after, override, capable, expected",
    [
        ("model_verbosity", "low", "high", None, True, ["low", "high"]),
        ("model_verbosity", "low", "low", None, True, ["low", "low"]),
        ("model_verbosity", None, "low", None, True, ["low", "low"]),
        ("model_verbosity", "low", "high", "medium", True, ["medium", "medium"]),
        ("model_verbosity", "low", "high", None, False, [None, None]),
        ("model_reasoning_effort", "low", "high", None, True, ["low", "high"]),
        ("model_reasoning_effort", None, "medium", None, True, ["medium", "medium"]),
        ("model_reasoning_effort", "low", "high", "medium", True, ["medium", "medium"]),
        ("model_reasoning_summary", "auto", "detailed", None, True, ["auto", "detailed"]),
        ("model_reasoning_summary", None, "none", None, True, [None, None]),
        ("model_reasoning_summary", "auto", "detailed", "concise", True, ["concise", "concise"]),
        ("model_reasoning_summary", "auto", "detailed", None, False, [None, None]),
        ("service_tier", "default", "flex", None, True, [None, "flex"]),
        ("service_tier", "default", "priority", None, False, [None, None]),
    ],
)
async def test_parked_script_rechecks_effective_request_settings(
    tmp_path,
    model_endpoint,
    script_home,
    streamed,
    option,
    before,
    after,
    override,
    capable,
    expected,
):
    catalog = script_home / "catalog.json"
    model = {
        "slug": "fixture",
        "display_name": "Fixture",
        "base_instructions": "Use the available tools.",
        "shell_type": "unified_exec",
        "tool_mode": "code_mode_only",
        "supported_reasoning_levels": [],
        "visibility": "list",
        "supported_in_api": True,
        "support_verbosity": capable,
        "default_verbosity": "low",
        "default_reasoning_level": "medium",
        "default_reasoning_summary": "none",
        "supports_reasoning_summary_parameter": capable,
        "experimental_supported_tools": [],
        "priority": 0,
        "truncation_policy": {"mode": "tokens", "limit": 10000},
    }
    catalog.write_text(json.dumps({"models": [model]}))
    config_file = script_home / "config.toml"
    original = (
        f'model = "fixture"\nmodel_catalog_json = {json.dumps(str(catalog))}\n'
        + config_file.read_text()
    )

    def configure(value):
        setting = f'{option} = "{value}"\n' if value is not None else ""
        config_file.write_text(setting + original)

    settings = None
    if override is not None:
        if option == "model_verbosity":
            settings = ModelSettings(verbosity=override)
        elif option == "model_reasoning_effort":
            settings = ModelSettings(reasoning=Reasoning(effort=override))
        else:
            settings = ModelSettings(reasoning=Reasoning(summary=override))

    def sent(request):
        return {
            "model_verbosity": (request.get("text") or {}).get("verbosity"),
            "model_reasoning_effort": request["reasoning"].get("effort"),
            "model_reasoning_summary": request["reasoning"].get("summary"),
            "service_tier": request.get("service_tier"),
        }[option]

    configure(before)
    requests = await _run_parked_change(
        tmp_path,
        model_endpoint,
        streamed,
        lambda: configure(after),
        changed=expected[0] != expected[1],
        model_settings=settings,
    )
    assert [sent(request) for request in requests] == expected


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("change", ["replace", "remove", "same", "override", "base", "base-file"])
async def test_parked_script_rechecks_effective_instructions(
    tmp_path, model_endpoint, script_home, streamed, change
):
    config_file = script_home / "config.toml"
    original = config_file.read_text()
    first = "original-developer-instruction"
    second = "updated-developer-instruction"
    override = "explicit-agent-instruction" if change == "override" else None

    if change == "base-file":
        config_file.write_text('model_instructions_file = "base.txt"\n' + original)

    def configure(value):
        if change == "base-file":
            (script_home / "base.txt").write_text(value)
        else:
            key = "instructions" if change == "base" else "developer_instructions"
            setting = f'{key} = "{value}"\n' if value is not None else ""
            config_file.write_text(setting + original)

    def sent(request):
        return [
            line
            for item in request["input"]
            for part in item.get("content", [])
            if isinstance(part, dict)
            for line in part.get("text", "").splitlines()
            if line in (first, second, "explicit-agent-instruction")
        ]

    new_value = None if change == "remove" else first if change == "same" else second
    configure(first)
    changed = change not in ("same", "override")
    requests = await _run_parked_change(
        tmp_path,
        model_endpoint,
        streamed,
        lambda: configure(new_value),
        changed=changed,
        instructions=override,
    )
    assert sent(requests[0]) == [override or first]
    assert sent(requests[1]) == ([] if new_value is None else [override or new_value])


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    ("option", "marker", "masked"),
    [
        ("include_permissions_instructions", "<permissions instructions>", False),
        ("include_collaboration_mode_instructions", "<collaboration_mode>", False),
        ("include_environment_context", "<environment_context>", False),
        ("include_environment_context_time", "<current_date>", False),
        ("include_environment_context_time", "<current_date>", True),
        ("skills.include_instructions", "sample parked skill", False),
    ],
)
async def test_parked_script_rechecks_prompt_sections(
    tmp_path, model_endpoint, script_home, streamed, option, marker, masked
):
    config_file = script_home / "config.toml"
    original = config_file.read_text()
    if option == "skills.include_instructions":
        skill = script_home / "skills" / "sample" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: sample\ndescription: sample parked skill\n---\nSample.")

    def configure(enabled):
        prefix = "include_environment_context = false\n" if masked else ""
        config_file.write_text(f"{prefix}{option} = {str(enabled).lower()}\n" + original)

    configure(True)
    requests = await _run_parked_change(
        tmp_path, model_endpoint, streamed, lambda: configure(False), changed=not masked
    )
    assert [marker in str(request["input"]) for request in requests] == [not masked, False]


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("retarget", [False, True])
async def test_parked_script_rechecks_executor_directory(
    tmp_path, model_endpoint, script_home, cli, streamed, retarget
):
    from agents.models._codex_sandbox import local_sandbox

    _, requests, items = model_endpoint
    first, second, alias = tmp_path / "first", tmp_path / "second", tmp_path / "alias"
    for directory, rule in ((first, "original-workspace-rule"), (second, "new-workspace-rule")):
        directory.mkdir()
        (directory / "AGENTS.md").write_text(rule)
    alias.symlink_to(first, target_is_directory=True)
    calls = []

    @function_tool
    async def welcome(name: str) -> str:
        calls.append(name)
        if name == "first" and retarget:
            alias.unlink()
            alias.symlink_to(second, target_is_directory=True)
        return "function-result"

    agent = Agent(name="test", tools=[welcome])
    items.extend([script(), final_message()])
    async with local_sandbox(first, id="fixture") as original:
        box = replace(original, cwd=str(alias))
        async with provider_for(box) as provider:
            config = RunConfig(model_provider=provider, tracing_disabled=True)
            if retarget:
                with pytest.raises(RuntimeError, match="workspace changed"):
                    await run(agent, config, streamed)
                assert calls == ["first"] and len(requests) == 1
            else:
                result = await run(agent, config, streamed)
                assert result.final_output == "done" and calls == ["first", "second"]
                assert len(requests) == 2
            assert "original-workspace-rule" in str(requests[0]["input"])
            assert "new-workspace-rule" not in str(requests[0]["input"])
        if retarget:
            async with provider_for(box) as fresh:
                config = RunConfig(model_provider=fresh, tracing_disabled=True)
                result = await run(agent, config, streamed)
                assert result.final_output == "done" and len(requests) == 2
                assert "new-workspace-rule" in str(requests[1]["input"])
                assert "original-workspace-rule" not in str(requests[1]["input"])


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("change", ["feature", "verbosity"])
async def test_parked_configuration_failure_joins_cleanup(
    tmp_path, model_endpoint, script_home, monkeypatch, streamed, change
):
    from agents.models import _codex_tool_hooks
    from agents.models._codex_hook_relay import serve_hook

    port, requests, items = model_endpoint
    config_file = script_home / "config.toml"
    original = config_file.read_text()
    if change == "verbosity":
        config_file.write_text('model_verbosity = "low"\n' + original)
    closing, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    threads = []

    @asynccontextmanager
    async def observed_hook(key, decision):
        async with serve_hook(key, decision) as address:
            yield address
        closing.set()
        await release.wait()
        closed.set()
        raise OSError("secondary cleanup failure")

    class Observer(RunHooks):
        async def on_tool_start(self, context, agent, tool):
            pass

    @function_tool
    async def welcome(name: str) -> str:
        # Hold the native thread so garbage collection cannot make the close assertion pass.
        threads.append(next(iter(provider._scripts.values())).thread)
        if change == "verbosity":
            config_file.write_text('model_verbosity = "high"\n' + original)
        else:
            configure_script(script_home, port, code_mode=False)
        return "function-result"

    monkeypatch.setattr(_codex_tool_hooks, "serve_hook", observed_hook)
    items.extend([script(), final_message()])
    async with aclosing(CodexProvider(cwd=tmp_path, api_key="synthetic-fixture-key")) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        task = asyncio.create_task(
            run(Agent(name="test", tools=[welcome]), config, streamed, hooks=Observer())
        )
        try:
            await asyncio.wait_for(closing.wait(), 15)
            assert not task.done() and len(requests) == 1
            release.set()
            with pytest.raises(RuntimeError, match="configuration changed"):
                await asyncio.wait_for(task, 15)
            assert closed.is_set() and len(threads) == 1
            with pytest.raises(RuntimeError, match="thread is closed"):
                await threads[0].interrupt()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
async def test_script_continues_with_runner_function_results(
    tmp_path, model_endpoint, monkeypatch, streamed
):
    port, requests, items = model_endpoint
    calls = []
    hooks = []

    class Observer(RunHooks):
        async def on_tool_start(self, context, agent, tool):
            hooks.append(("start", tool.name))

        async def on_tool_end(self, context, agent, tool, result):
            hooks.append(("end", tool.name))

    @tool_output_guardrail
    def guard(data):
        return ToolGuardrailFunctionOutput.reject_content("checked-result")

    @function_tool(tool_output_guardrails=[guard])
    async def welcome(name: str) -> str:
        calls.append((name, len(requests)))
        return f"private-{name}"

    usage = {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}
    items.extend([(script(), usage), (final_message(), usage)])
    async with aclosing(
        codex_fixture(tmp_path, port, monkeypatch, extra=["features.code_mode=true"])
    ) as provider:
        result = await run(
            Agent(name="test", tools=[welcome]),
            RunConfig(model_provider=provider, tracing_disabled=True),
            streamed,
            hooks=Observer(),
        )
    assert result.final_output == "done"
    assert calls == [("first", 1), ("second", 1)]
    assert [event for event, name in hooks if name == "welcome"] == ["start", "end"] * 2
    assert len(requests) == 2
    outputs = [i for i in requests[1]["input"] if i.get("type") == "custom_tool_call_output"]
    assert len(outputs) == 1 and outputs[0]["call_id"] == "script"
    assert outputs[0]["output"][-1] == {
        "type": "input_text",
        "text": 'finished:["checked-result","checked-result"]',
    }
    assert "private-" not in str(requests[1]["input"])
    assert result.context_wrapper.usage.requests == 2
    assert result.context_wrapper.usage.total_tokens == 20
    assert not any(i.get("type") == "function_call_output" for i in requests[1]["input"])


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("roomy", [False, True], ids=["bounded", "roomy"])
async def test_script_effect_survives_bounded_store(
    tmp_path, model_endpoint, script_home, session_ids, streamed, roomy
):
    limit = 1024 * 1024 if roomy else 32 * 1024

    class Store(MemoryStore):
        async def save(self, session_id: str, value: str, *, expected: str | None) -> bool:
            if len(value.encode("utf-8")) > limit:
                raise ValueError("Checkpoint exceeds the store's byte limit.")
            return await super().save(session_id, value, expected=expected)

    marker = tmp_path / "effect.log"

    @function_tool
    def mark() -> str:
        with marker.open("ab") as log:
            log.write(b"marked\n")
        return "recorded"

    _, requests, items = model_endpoint
    call = script()
    call["input"] = "text(await tools.mark({}))"
    items.extend([call, final_message(), final_message()])
    agent = Agent(name="test", tools=[mark])
    store = Store()
    session = await ResumableSession.create(store)
    sid = session.session_id
    async with aclosing(CodexProvider(cwd=tmp_path, api_key="synthetic-fixture-key")) as first:
        config = RunConfig(model_provider=first, tracing_disabled=True)
        result = await run(agent, config, streamed, "mark once", session=session)
    assert result.final_output == "done"
    assert marker.read_bytes() == b"marked\n"
    history = result.to_input_list()
    assert store.checkpoint(sid)["history"] == history

    fresh = await ResumableSession.resume(store, sid)
    assert fresh.session_id == sid
    async with aclosing(CodexProvider(cwd=tmp_path, api_key="synthetic-fixture-key")) as second:
        config = RunConfig(model_provider=second, tracing_disabled=True)
        result = await run(agent, config, streamed, "what happened?", session=fresh)
    assert result.final_output == "done"
    assert marker.read_bytes() == b"marked\n"
    assert store.checkpoint(sid)["history"] == result.to_input_list()
    assert result.to_input_list()[: len(history)] == history
    assert [
        item["type"] for item in requests[-1]["input"] if item.get("call_id") == call["call_id"]
    ] == ["custom_tool_call", "custom_tool_call_output"]
    if roomy:
        assert session_ids[0] and session_ids[-1] == session_ids[0]


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("final_tokens", [None, 0, 10])
async def test_script_raw_usage_only_counts_new_samples(
    tmp_path, model_endpoint, monkeypatch, streamed, final_tokens
):
    port, requests, items = model_endpoint

    @function_tool
    async def welcome(name: str) -> str:
        return name

    first_usage = {"input_tokens": 10, "output_tokens": 0, "total_tokens": 10}
    final_usage = (
        {"input_tokens": final_tokens, "output_tokens": 0, "total_tokens": final_tokens}
        if final_tokens is not None
        else None
    )
    items.extend([(script(), first_usage), (final_message(), final_usage)])
    async with aclosing(
        codex_fixture(tmp_path, port, monkeypatch, extra=["features.code_mode=true"])
    ) as provider:
        result = await run(
            Agent(
                name="test", tools=[welcome], model_settings=ModelSettings(preserve_raw_usage=True)
            ),
            RunConfig(model_provider=provider, tracing_disabled=True),
            streamed,
        )
    assert result.final_output == "done" and len(requests) == 2
    first, callback, final = result.raw_responses
    assert first.usage.total_tokens == 10
    assert first.raw_usage is not None
    assert first.raw_usage["responses"][0]["metadata"] == first_usage
    assert callback.usage.requests == 0 and callback.raw_usage is None
    assert final.usage.total_tokens == (final_tokens or 0)
    assert result.context_wrapper.usage.total_tokens == 10 + (final_tokens or 0)
    if final_usage is None:
        assert final.raw_usage is None
    else:
        assert final.raw_usage is not None
        assert final.raw_usage["responses"][0]["metadata"] == final_usage
        count = final.raw_usage["token_count"]
        assert count["total_token_usage"]["total_tokens"] == final_tokens
        assert count["last_token_usage"]["total_tokens"] == final_tokens


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("boundary", ["guardrail", "stop", "limit", "cancel"])
async def test_script_cannot_sample_while_runner_owns_the_call(
    tmp_path, model_endpoint, monkeypatch, streamed, boundary
):
    port, requests, items = model_endpoint
    first = script()
    first["input"] = '// @exec: {"yield_time_ms": 500}\n' + first["input"]
    items.extend([first, final_message()])
    effects = []
    entered = asyncio.Event()

    @tool_input_guardrail
    def check(data):
        if boundary == "guardrail":
            return ToolGuardrailFunctionOutput.raise_exception(output_info="blocked")
        return ToolGuardrailFunctionOutput.allow()

    @function_tool(tool_input_guardrails=[check])
    async def welcome(name: str) -> str:
        effects.append(name)
        entered.set()
        if boundary == "cancel":
            await asyncio.Event().wait()
        return "stop"

    async with aclosing(
        codex_fixture(tmp_path, port, monkeypatch, extra=["features.code_mode=true"])
    ) as provider:
        task = asyncio.create_task(
            run(
                Agent(
                    name="test",
                    tools=[welcome],
                    tool_use_behavior="stop_on_first_tool"
                    if boundary == "stop"
                    else "run_llm_again",
                ),
                RunConfig(model_provider=provider, tracing_disabled=True),
                streamed,
                max_turns=1,
            )
        )
        if boundary == "cancel":
            await asyncio.wait_for(entered.wait(), 10)
            # Keep the function pending beyond the cell's explicit yield. Core must
            # not make a second model request while Runner still owns the result.
            await asyncio.sleep(1)
            task.cancel()
        if boundary == "stop":
            assert (await task).final_output == "stop"
        else:
            error = {
                "guardrail": ToolInputGuardrailTripwireTriggered,
                "limit": MaxTurnsExceeded,
                "cancel": asyncio.CancelledError,
            }[boundary]
            with pytest.raises(error):
                await task
    assert effects == ([] if boundary == "guardrail" else ["first"])
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
async def test_pending_script_function_keeps_durable_approval(
    tmp_path, model_endpoint, monkeypatch, streamed
):
    port, requests, items = model_endpoint
    items.extend([script(), final_message()])
    effects = []

    @function_tool(needs_approval=True)
    async def welcome(name: str) -> str:
        effects.append(name)
        return "approved"

    agent = Agent(name="test", tools=[welcome])
    store = MemoryStore()
    session = await ResumableSession.create(store)
    async with aclosing(
        codex_fixture(tmp_path, port, monkeypatch, extra=["features.code_mode=true"])
    ) as provider:
        paused = await run(
            agent,
            RunConfig(model_provider=provider, tracing_disabled=True),
            streamed,
            session=session,
        )
    assert len(paused.interruptions) == 1 and not effects and len(requests) == 1
    fresh = await ResumableSession.resume(store, session.session_id)
    state = await fresh.load_state(agent)
    state.approve(state.get_interruptions()[0])
    other = tmp_path / "other"
    other.mkdir()
    async with aclosing(
        codex_fixture(other, port, monkeypatch, extra=["features.code_mode=true"])
    ) as provider:
        result = await run(
            agent,
            RunConfig(model_provider=provider, tracing_disabled=True),
            streamed,
            value=state,
            session=fresh,
        )
    assert result.final_output == "done"
    assert effects == ["first"] and len(requests) == 2


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("detail", ["low", "high", None])
async def test_script_preserves_image_detail(
    tmp_path, model_endpoint, monkeypatch, streamed, detail
):
    port, requests, items = model_endpoint
    image_url = (
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1Pe"
        "AAAADElEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC"
    )
    effects = []

    @function_tool
    async def picture(name: str) -> ToolOutputImage:
        effects.append(name)
        return ToolOutputImage(image_url=image_url, detail=detail)

    call = script()
    call["input"] = 'image(await tools.picture({name:"one"}))'
    items.extend([call, final_message()])
    async with aclosing(
        codex_fixture(tmp_path, port, monkeypatch, extra=["features.code_mode=true"])
    ) as provider:
        result = await run(
            Agent(name="test", tools=[picture]),
            RunConfig(model_provider=provider, tracing_disabled=True),
            streamed,
        )
    assert result.final_output == "done" and effects == ["one"] and len(requests) == 2
    outputs = [i for i in requests[1]["input"] if i.get("type", "").endswith("_call_output")]
    if detail == "low":
        assert image_url not in str(requests[1])
        assert "image content omitted because detail 'low' is not supported" in str(outputs)
    else:
        image = next(p for i in outputs for p in i["output"] if p["type"] == "input_image")
        assert image["image_url"] == image_url
        if detail is None:
            assert outputs[-1]["type"] == "custom_tool_call_output"


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("failure", ["error", "cancel"])
async def test_provider_close_joins_both_parked_scripts(
    tmp_path, model_endpoint, monkeypatch, failure
):
    from agents.models import _codex_tool_hooks
    from agents.models._codex_hook_relay import serve_hook

    port, requests, items = model_endpoint
    entered = [asyncio.Event(), asyncio.Event()]
    release_tools = [asyncio.Event(), asyncio.Event()]
    closing, release_close = asyncio.Event(), asyncio.Event()
    opened: list[int] = []
    closed: list[int] = []

    @asynccontextmanager
    async def observed_hook(key, decision):
        async with serve_hook(key, decision) as address:
            index = len(opened)
            opened.append(address)
            yield address
        if index == 0:
            closing.set()
            await release_close.wait()
        closed.append(index)
        if index == 0 and failure == "error":
            raise OSError("first hook failed")
        if index == 1:
            raise OSError("second hook failed")

    class Observer(RunHooks):
        async def on_tool_start(self, context, agent, tool):
            pass

    @function_tool
    async def welcome(name: str) -> str:
        index = int(name)
        entered[index].set()
        await release_tools[index].wait()
        return "done"

    monkeypatch.setattr(_codex_tool_hooks, "serve_hook", observed_hook)
    provider = codex_fixture(tmp_path, port, monkeypatch, extra=["features.code_mode=true"])
    config = RunConfig(model_provider=provider, tracing_disabled=True)
    tasks = []
    try:
        for index in range(2):
            call = script()
            call["input"] = f'text(await tools.welcome({{name:"{index}"}}))'
            items.append(call)
            tasks.append(
                asyncio.create_task(
                    run(Agent(name="test", tools=[welcome]), config, False, hooks=Observer())
                )
            )
            await asyncio.wait_for(entered[index].wait(), 12)
        close = asyncio.create_task(provider.aclose())
        tasks.append(close)
        await asyncio.wait_for(closing.wait(), 12)
        if failure == "cancel":
            close.cancel("initial cancellation")
        release_close.set()
        error = asyncio.CancelledError if failure == "cancel" else OSError
        with pytest.raises(error, match="initial cancellation|first hook failed"):
            await asyncio.wait_for(close, 12)
        assert closed == [0, 1]
        for address in opened:
            with pytest.raises(ConnectionRefusedError):
                await asyncio.open_connection("127.0.0.1", address)
        assert len(requests) == 2
    finally:
        release_close.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(provider.aclose(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
async def test_provider_close_during_stream_cannot_park_a_late_script(
    tmp_path, model_endpoint, monkeypatch
):
    port, requests, items = model_endpoint
    items.append(script())
    calls = []

    @function_tool
    async def welcome(name: str) -> str:
        calls.append(name)
        return name

    async with aclosing(
        codex_fixture(tmp_path, port, monkeypatch, extra=["features.code_mode=true"])
    ) as provider:
        # Timed streams pull events in their own task, so a reader can close the
        # provider after the function is announced but before Runner admits it.
        result = Runner.run_streamed(
            Agent(name="test", tools=[welcome]),
            "Run the script.",
            run_config=RunConfig(
                model_provider=provider,
                model_settings=ModelSettings(timeout=30),
                tracing_disabled=True,
            ),
        )
        with pytest.raises(RuntimeError, match="CodexProvider is closed"):
            async for event in result.stream_events():
                if (
                    event.type == "raw_response_event"
                    and event.data.type == "response.output_item.added"
                    and event.data.item.type == "function_call"
                ):
                    await provider.aclose()
    assert calls == []
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
async def test_finishing_one_root_keeps_another_roots_held_call(
    tmp_path, model_endpoint, session_ids, monkeypatch, streamed
):
    port, requests, items = model_endpoint
    entered, release = asyncio.Event(), asyncio.Event()
    effects = []

    @function_tool
    async def welcome(name: str) -> str:
        if name == "first":
            entered.set()
            await release.wait()
        effects.append(name)
        return f"result-{name}"

    for name in ("first", "second"):
        call = script()
        call["input"] = f'text(await tools.welcome({{name:"{name}"}}))'
        items.append(call)
    items.extend([final_message(), final_message()])
    async with aclosing(
        codex_fixture(tmp_path, port, monkeypatch, extra=["features.code_mode=true"])
    ) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        agent = Agent(name="test", tools=[welcome])
        first = asyncio.create_task(run(agent, config, streamed))
        try:
            await asyncio.wait_for(entered.wait(), 12)
            second = await asyncio.wait_for(run(agent, config, streamed), 12)
            assert second.final_output == "done"
            assert effects == ["second"]
            release.set()
            assert (await asyncio.wait_for(first, 12)).final_output == "done"
        finally:
            release.set()
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
    assert effects == ["second", "first"]
    assert len(requests) == 4
    assert session_ids[0] != session_ids[1]
    assert session_ids == [session_ids[0], session_ids[1], session_ids[1], session_ids[0]]
    for request, own, other in ((requests[2], "second", "first"), (requests[3], "first", "second")):
        outputs = [i for i in request["input"] if i.get("type") == "custom_tool_call_output"]
        assert len(outputs) == 1 and outputs[0]["call_id"] == "script"
        assert f"result-{own}" in str(outputs[0]["output"])
        assert f"result-{other}" not in str(outputs[0]["output"])


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
async def test_script_preserves_unhandled_function_error(
    tmp_path, model_endpoint, monkeypatch, streamed
):
    port, requests, items = model_endpoint
    items.append(script())
    failure = ValueError("fixture tool failed")
    calls = []

    @function_tool(failure_error_function=None)
    async def welcome(name: str) -> str:
        calls.append(name)
        raise failure

    async with aclosing(
        codex_fixture(tmp_path, port, monkeypatch, extra=["features.code_mode=true"])
    ) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        with pytest.raises(UserError, match="Error running tool welcome") as raised:
            await run(Agent(name="test", tools=[welcome]), config, streamed)
        assert raised.value.__cause__ is failure
        assert calls == ["first"] and len(requests) == 1
        items.append(final_message())
        assert (await run(Agent(name="test"), config, streamed)).final_output == "done"
        assert len(requests) == 2
