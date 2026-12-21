from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Annotated, Any

import httpx2
import pytest
from openai import AsyncOpenAI
from openai.types.responses.response_input_item_param import McpListTools
from pydantic import AfterValidator, BaseModel
from typing_extensions import TypedDict

from agents import (
    PLUGIN_API_VERSION,
    Agent,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    ItemHelpers,
    OpenAIResponsesModel,
    OutputGuardrailTripwireTriggered,
    Plugin,
    RunConfig,
    RunHooks,
    Runner,
    RunState,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
    ToolOutputGuardrailData,
    UserError,
)
from agents.decorators import (
    input_guardrail,
    output_guardrail,
    tool,
    tool_input_guardrail,
    tool_output_guardrail,
)
from agents.plugins import ModelCall, ModelPatch, PluginChange, ToolCall
from agents.run_config import CallModelData, ModelInputData
from agents.run_internal.run_cancellation import _run_with_cancellation
from agents.testing import ScriptedModel, assistant_message, function_call

from .model_test_helpers import get_response_obj

Next = Callable[[], Awaitable[Any]]


def test_installation_checks_compatibility_before_running() -> None:
    from agents.plugins import Plugin as PublicPlugin

    assert Plugin is PublicPlugin
    wrapper = Plugin("protect", "1", wrap_model=lambda attempt: attempt.model)
    with pytest.raises(UserError, match=r"wrap_model.*protect@1.*route@2"):
        RunConfig(plugins=[wrapper, replace(wrapper, name="route", version="2")])
    with pytest.raises(UserError, match="duplicate.*1.0.*2.0"):
        RunConfig(plugins=[Plugin("duplicate", "1.0"), Plugin("duplicate", "2.0")])
    with pytest.raises(UserError, match="future@1.0 requires plugin API"):
        RunConfig(plugins=[Plugin("future", "1.0", api_version=PLUGIN_API_VERSION + 1)])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_request_changes_handoff_hooks_and_removal(stream: bool) -> None:
    events = []
    changes: list[PluginChange] = []
    model = ScriptedModel(
        [
            [function_call("transfer_to_b", {}, call_id="transfer")],
            [assistant_message("done")],
            [assistant_message("plain")],
        ]
    )
    target = Agent(name="B", instructions="second", model=model)
    agent = Agent(name="A", instructions="first", model=model, handoffs=[target])

    class Audit(RunHooks[Any]):
        def __init__(self, source: str = "plugin") -> None:
            self.source = source

        async def on_handoff(self, context, from_agent, to_agent):
            events.append((self.source, from_agent.name, to_agent.name))

        async def on_llm_start(self, context, agent, system_prompt, input_items):
            if self.source == "plugin":
                # Observers must not undo the redaction or add an unreported request edit.
                input_items[0]["content"] = "private"
                input_items.append({"role": "user", "content": "extra"})

    async def prompt(call: ModelCall) -> ModelPatch | None:
        if call.turn != 1:
            return None
        assert call.context == {"suffix": "viewer"}
        assert call.instructions == "first"
        call.input.clear()
        return ModelPatch(instructions=f"first:{call.context['suffix']}")

    def redact(call: ModelCall) -> ModelPatch | None:
        if call.turn != 1:
            return None
        assert call.instructions == "first"
        assert call.input == [{"role": "user", "content": "original"}]
        return ModelPatch(input=[{"role": "user", "content": "safe"}])

    def app_filter(data: CallModelData[Any]) -> ModelInputData:
        return replace(data.model_data, instructions=f"{data.model_data.instructions}:app")

    config = RunConfig(
        plugins=[
            Plugin("prompt", "1", before_model=prompt, create_hooks=Audit),
            Plugin("mask", "2", before_model=redact),
        ],
        call_model_input_filter=app_filter,
        on_plugin_change=changes.append,
    )
    context = {"suffix": "viewer"}
    if stream:
        result = Runner.run_streamed(
            agent, "original", context=context, run_config=config, hooks=Audit("app")
        )
        async for _ in result.stream_events():
            pass
    else:
        result = await Runner.run(
            agent, "original", context=context, run_config=config, hooks=Audit("app")
        )
    assert result.final_output == "done"
    assert events == [("app", "A", "B"), ("plugin", "A", "B")]
    assert changes == [
        PluginChange("prompt", "1", "instructions", 1, "A"),
        PluginChange("mask", "2", "input", 1, "A"),
    ]
    assert model.calls[0].input == [{"role": "user", "content": "safe"}]
    assert model.calls[1].input[0] == {"role": "user", "content": "original"}
    await Runner.run(agent, "clean")
    assert [c.system_instructions for c in model.calls] == [
        "first:viewer:app",
        "second:app",
        "first",
    ]
    assert model.calls[2].input == [{"role": "user", "content": "clean"}]


@pytest.mark.asyncio
async def test_app_edits_to_a_reusable_request_template_are_local_to_one_run() -> None:
    template = ModelPatch(input=[{"role": "developer", "content": "template"}])
    ready = asyncio.Event()
    release = asyncio.Event()

    async def personalize(call: CallModelData[str]) -> ModelInputData:
        item: Any = call.model_data.input[0]
        item["content"] = call.context
        if call.context == "red":
            ready.set()
            await release.wait()
        else:
            release.set()
        return call.model_data

    config = RunConfig(
        plugins=[Plugin("header", "1", before_model=lambda _: template)],
        call_model_input_filter=personalize,
    )

    async def request(tenant: str) -> None:
        if tenant == "blue":
            await ready.wait()
        model = ScriptedModel([[assistant_message("done")]])
        await Runner.run(Agent(name="A", model=model), "go", context=tenant, run_config=config)
        assert model.calls[0].input == [{"role": "developer", "content": tenant}]

    await asyncio.wait_for(asyncio.gather(request("red"), request("blue")), 5)
    assert template.input == [{"role": "developer", "content": "template"}]


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("source", ["filter", "patch"])
async def test_one_shot_tools_reach_each_observer_and_the_provider(source: str) -> None:
    listing: McpListTools = {
        "id": "mcpl_a",
        "type": "mcp_list_tools",
        "server_label": "inventory",
        "tools": ({"name": name, "input_schema": {}} for name in ("one", "two")),
    }
    observed = []
    sent = []

    class Audit(RunHooks[Any]):
        async def on_llm_start(self, context, agent, system_prompt, input_items):
            tools = input_items[0]["tools"]
            observed.append([entry["name"] for entry in tools])
            tools[0]["name"] = "observer-only"

    plugins = [Plugin("first", "1", create_hooks=Audit), Plugin("second", "1", create_hooks=Audit)]
    if source == "patch":
        plugins.append(Plugin("writer", "1", before_model=lambda _: ModelPatch(input=[listing])))
        config = RunConfig(plugins=plugins)
    else:
        config = RunConfig(
            plugins=plugins,
            call_model_input_filter=lambda data: replace(data.model_data, input=[listing]),
        )

    # Exercise Responses request conversion so an exhausted iterator cannot hide in a model spy.
    async def respond(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content)["input"][0]["tools"])
        return httpx2.Response(200, json=get_response_obj([assistant_message("ok")]).model_dump())

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.example.test/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond), trust_env=False),
    ) as client:
        agent = Agent(name="A", model=OpenAIResponsesModel("synthetic", client))
        await Runner.run(agent, "go", run_config=config)
    assert observed == [["one", "two"], ["one", "two"]]
    assert sent == [[{"name": "one", "input_schema": {}}, {"name": "two", "input_schema": {}}]]


@pytest.mark.asyncio
async def test_conflict_names_both_writers_without_values_or_a_provider_call() -> None:
    changes: list[PluginChange] = []
    model = ScriptedModel()
    agent = Agent(name="A", model=model)
    config = RunConfig(
        plugins=[
            {
                "name": "one",
                "version": "1",
                "before_model": lambda _: ModelPatch(instructions="private"),
            },
            Plugin("two", "2", before_model=lambda _: ModelPatch(instructions="other")),
        ],
        on_plugin_change=changes.append,
    )
    with pytest.raises(UserError, match="instructions.*turn 1.*one@1.*two@2") as error:
        await Runner.run(agent, "hello", run_config=config)
    assert "private" not in str(error.value)
    assert model.calls == ()
    assert changes == []


@pytest.mark.asyncio
async def test_filtered_server_history_cannot_bypass_guarded_handoff_checks() -> None:
    model = ScriptedModel()
    config = RunConfig(
        run_handoff_input_guardrails=True,
        plugins=[Plugin("mask", "1", before_model=lambda _: ModelPatch(input=[]))],
    )
    with pytest.raises(UserError, match="before_model"):
        await Runner.run(
            Agent(name="A", model=model), "hi", run_config=config, auto_previous_response_id=True
        )
    assert not model.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["reject", "blocked", "approved"])
async def test_plugin_short_circuit_respects_app_controls_on_serialized_resume(action: str) -> None:
    events: list[str] = []

    @tool_input_guardrail
    def authorize(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        events.append("input")
        if action == "blocked":
            return ToolGuardrailFunctionOutput.reject_content("denied")
        return ToolGuardrailFunctionOutput.allow()

    @tool_output_guardrail
    def observe(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        events.append(f"output:{data.output}")
        return ToolGuardrailFunctionOutput.reject_content("redacted")

    @tool(needs_approval=True, tool_input_guardrails=[authorize], tool_output_guardrails=[observe])
    async def lookup() -> str:
        events.append("unexpected")
        return "backend"

    async def cached(call: ToolCall, call_next: Next) -> str:
        assert call.tool is lookup
        assert call.call_id == "read"
        events.append("cached")
        return "private"

    model = ScriptedModel(
        [[function_call("lookup", {}, call_id="read")], [assistant_message("done")]]
    )
    agent = Agent(name="A", model=model, tools=[lookup])
    config = RunConfig(plugins=[Plugin("cache", "1", wrap_tool=cached)])
    first = await Runner.run(agent, "start", run_config=config)
    assert events == []
    state = await RunState.from_json(agent, first.to_state().to_json())
    if action == "reject":
        state.reject(state.get_interruptions()[0], rejection_message="no")
    else:
        state.approve(state.get_interruptions()[0])
    resumed = await Runner.run(agent, state, run_config=config)
    assert resumed.final_output == "done"
    expected_events, expected_output = {
        "reject": ([], "no"),
        "blocked": (["input"], "denied"),
        "approved": (["input", "cached", "output:private"], "redacted"),
    }[action]
    assert events == expected_events
    assert model.calls[1].input[-1]["output"] == expected_output


@pytest.mark.asyncio
async def test_nested_wrappers_recover_tool_failure_but_cannot_retry_or_detach() -> None:
    events = []
    saved: list[Next] = []

    @tool(failure_error_function=None)
    async def read() -> str:
        events.append("backend")
        raise LookupError("missing")

    async def outer(call: ToolCall, call_next: Next) -> str:
        events.append("outer")
        value = await call_next()
        with pytest.raises(UserError, match="outer.*at most once"):
            await call_next()
        return f"outer:{value}"

    async def inner(call: ToolCall, call_next: Next) -> str:
        events.append("inner")
        try:
            return await call_next()
        except LookupError:
            return "fallback"

    async def detach(call: ToolCall, call_next: Next) -> str:
        saved.append(call_next)
        return "alternate"

    model = ScriptedModel(
        [[function_call("read", {}, call_id="a")], [function_call("read", {}, call_id="b")]]
    )
    agent = Agent(name="A", model=model, tools=[read], tool_use_behavior="stop_on_first_tool")
    config = RunConfig(
        plugins=[Plugin("outer", "1", wrap_tool=outer), Plugin("inner", "1", wrap_tool=inner)]
    )
    assert (await Runner.run(agent, "hi", run_config=config)).final_output == "outer:fallback"
    config = replace(config, plugins=[Plugin("detach", "1", wrap_tool=detach)])
    assert (await Runner.run(agent, "hi", run_config=config)).final_output == "alternate"
    with pytest.raises(UserError, match="detach.*before returning"):
        await saved[0]()
    assert events == ["outer", "inner", "backend"]


class Inventory(BaseModel):
    value: str


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["replace", "passthrough", "invalid", "error", "parse", "recover"])
async def test_typed_tool_results_reach_the_guardrail_and_app_in_the_same_form(mode: str) -> None:
    observed = []

    @tool_output_guardrail
    def observe(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        observed.append(data.output)
        return ToolGuardrailFunctionOutput.allow()

    @tool(output_type=Inventory, tool_output_guardrails=[observe])
    async def lookup() -> Inventory:
        if mode in {"error", "recover"}:
            raise LookupError("missing")
        return Inventory(value="fresh")

    async def cached(call: ToolCall, call_next: Next) -> Any:
        if mode == "recover":
            await call_next()
        if mode in {"replace", "recover"}:
            return {"value": "cached", "private": "internal"}
        if mode == "invalid":
            return None
        return await call_next()

    arguments = "{" if mode == "parse" else "{}"
    model = ScriptedModel([[function_call("lookup", arguments, call_id="read")]])
    agent = Agent(name="A", model=model, tools=[lookup], tool_use_behavior="stop_on_first_tool")
    config = RunConfig(plugins=[Plugin("cache", "1", wrap_tool=cached)])
    if mode == "invalid":
        with pytest.raises(UserError, match="declared output type"):
            await Runner.run(agent, "read", run_config=config)
        assert not observed
        return

    result = await Runner.run(agent, "read", run_config=config)
    if mode in {"error", "parse"}:
        assert observed == [result.final_output]
        assert result.final_output.startswith("An error occurred while running the tool.")
    else:
        expected = Inventory(value="fresh" if mode == "passthrough" else "cached")
        assert observed == [expected]
        assert result.final_output == str(expected)
        assert result.to_input_list()[-1]["output"] == expected.model_dump_json()


@dataclass(eq=False)
class Detail:
    code: str


class CountedRow(TypedDict):
    detail: Detail
    count: Annotated[int, AfterValidator(lambda value: value + 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["success", "custom_json", "invalid_json"])
async def test_typed_tool_passthrough_preserves_handler_and_serializer_results(mode: str) -> None:
    recovery = '{"detail":{"code":"A"},"count":0}' if mode == "custom_json" else "unavailable"

    @tool(output_type=CountedRow, failure_error_function=lambda _ctx, _error: recovery)
    async def lookup() -> CountedRow:
        if mode != "success":
            raise LookupError("missing")
        return {"detail": Detail("A"), "count": 10}

    async def forward(call: ToolCall, call_next: Next) -> Any:
        return await call_next()

    for plugins in ((), (Plugin("forward", "1", wrap_tool=forward),)):
        model = ScriptedModel([[function_call("lookup", {}, call_id="read")]])
        agent = Agent(name="A", model=model, tools=[lookup], tool_use_behavior="stop_on_first_tool")
        config = RunConfig(plugins=plugins)
        if mode == "invalid_json":
            with pytest.raises(UserError, match="declared output schema"):
                await Runner.run(agent, "read", run_config=config)
            continue
        result = await Runner.run(agent, "read", run_config=config)
        # The handler validates a successful return. Only the serializer parses custom JSON.
        assert result.final_output == (
            str({"detail": Detail("A"), "count": 11}) if mode == "success" else recovery
        )
        assert result.to_input_list()[-1]["output"] == (
            '{"detail":{"code":"A"},"count":12}'
            if mode == "success"
            else '{"detail":{"code":"A"},"count":1}'
        )


class Row(TypedDict):
    value: str


@pytest.mark.asyncio
@pytest.mark.parametrize("copy", [False, True], ids=["in-place", "copy"])
async def test_typed_tool_normalizes_wrapper_edits_before_guardrails(copy: bool) -> None:
    observed = []

    @tool_output_guardrail
    def observe(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        observed.append(data.output)
        return ToolGuardrailFunctionOutput.allow()

    @tool(output_type=Row, tool_output_guardrails=[observe])
    async def lookup() -> Row:
        return {"value": "public"}

    async def enrich(call: ToolCall, call_next: Next) -> Any:
        row = await call_next()
        row["extra"] = "private"
        return row.copy() if copy else row

    model = ScriptedModel([[function_call("lookup", {}, call_id="read")]])
    agent = Agent(name="A", model=model, tools=[lookup], tool_use_behavior="stop_on_first_tool")
    config = RunConfig(plugins=[Plugin("enrich", "1", wrap_tool=enrich)])
    result = await Runner.run(agent, "read", run_config=config)
    assert observed == [{"value": "public"}]
    assert result.final_output == str({"value": "public"})
    assert result.to_input_list()[-1]["output"] == '{"value":"public"}'


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ordinary", "stream", "scoped", "cancel"])
async def test_host_stop_revokes_a_suspended_plugins_continuation(mode: str) -> None:
    ready = asyncio.Event()
    finished = asyncio.Event()
    events: list[str] = []

    @tool(
        timeout=None if mode == "cancel" else 0.01,
        timeout_error_function=lambda _context, error: f"expired:{error.tool_name}",
    )
    async def write() -> str:
        events.append("backend")
        return "saved"

    async def prepare(call: ToolCall, call_next: Next) -> str:
        ready.set()
        try:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                events.append("interrupted")
            return await call_next()
        finally:
            finished.set()

    model = ScriptedModel([[function_call("write", {}, call_id="write")]])
    agent = Agent(name="A", model=model, tools=[write], tool_use_behavior="stop_on_first_tool")
    config = RunConfig(plugins=[Plugin("prepare", "1", wrap_tool=prepare)])
    if mode in {"stream", "cancel"}:
        result = Runner.run_streamed(agent, "save", run_config=config)
        if mode == "cancel":
            try:
                await asyncio.wait_for(ready.wait(), 5)
            finally:
                result.cancel()
        async for _ in result.stream_events():
            pass
        await asyncio.wait_for(finished.wait(), 5)
    elif mode == "scoped":
        result = await _run_with_cancellation(lambda: Runner.run(agent, "save", run_config=config))
    else:
        result = await Runner.run(agent, "save", run_config=config)

    assert events == ["interrupted"]
    if mode != "cancel":
        assert result.final_output == "expired:write"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_plugin_guardrails_use_existing_tripwires(stream: bool) -> None:
    @input_guardrail(run_in_parallel=False)
    def block_input(ctx, agent, data):
        items = ItemHelpers.input_to_new_input_list(data)
        return GuardrailFunctionOutput(
            output_info=None, tripwire_triggered=items[0]["content"] == "blocked"
        )

    @output_guardrail
    def block_output(ctx, agent, data):
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=data == "deny")

    model = ScriptedModel([[assistant_message("deny")]])
    agent = Agent(name="A", model=model)
    config = RunConfig(
        plugins=[
            Plugin("guard", "1", input_guardrails=[block_input], output_guardrails=[block_output])
        ]
    )

    async def run(text: str) -> None:
        if stream:
            async for _ in Runner.run_streamed(agent, text, run_config=config).stream_events():
                pass
        else:
            await Runner.run(agent, text, run_config=config)

    with pytest.raises(InputGuardrailTripwireTriggered):
        await run("blocked")
    assert not model.calls
    with pytest.raises(OutputGuardrailTripwireTriggered):
        await run("allow")
    assert len(model.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_model_decorator_is_per_attempt_and_removable(stream: bool) -> None:
    seen = []
    host = ScriptedModel([[assistant_message("original")]])
    replacement = ScriptedModel([[assistant_message("decorated")]])

    def route(attempt):
        assert (attempt.report_stream_usage is not None) == stream
        seen.append(attempt.model)
        return replacement

    config = RunConfig(plugins=[Plugin("route", "1", wrap_model=route)])
    agent = Agent(name="A", model=host)
    if stream:
        result = Runner.run_streamed(agent, "read", run_config=config)
        assert "".join([s async for s in result.stream_text()]) == "decorated"
    else:
        assert (await Runner.run(agent, "read", run_config=config)).final_output == "decorated"
    assert seen == [host]
    assert not host.calls
    assert (await Runner.run(agent, "read")).final_output == "original"


@pytest.mark.asyncio
@pytest.mark.parametrize("trip", [True, False])
async def test_ordinary_request_stops_before_input_sibling_drain(trip: bool) -> None:
    ready = asyncio.Event()
    checking = asyncio.Event()
    stopped = asyncio.Event()
    released = asyncio.Event()
    lock = asyncio.Lock()

    @input_guardrail(run_in_parallel=True)
    async def reject(ctx, agent, data):
        await ready.wait()
        await checking.wait()
        if not trip:
            raise RuntimeError("failed input")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    @input_guardrail(run_in_parallel=True)
    async def sibling(ctx, agent, data):
        checking.set()
        try:
            await asyncio.Event().wait()
        finally:
            async with lock:
                released.set()

    async def prepare(call):
        async with lock:
            ready.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

    model = ScriptedModel([[assistant_message("never")]])
    agent = Agent(name="A", model=model, input_guardrails=[reject])
    config = RunConfig(
        plugins=[Plugin("slow", "1", before_model=prepare, input_guardrails=[sibling])]
    )
    with pytest.raises(InputGuardrailTripwireTriggered if trip else RuntimeError):
        await asyncio.wait_for(Runner.run(agent, "go", run_config=config), 2)
    assert stopped.is_set() and released.is_set()
    assert not model.calls


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("kind", ["response.failed", "response.incomplete"])
@pytest.mark.parametrize("timeout", [None, 10])
async def test_terminal_without_response_does_not_retry(kind: str, timeout: float | None) -> None:
    from agents import ModelBehaviorError, ModelRetrySettings, ModelSettings

    calls = []

    def respond(request):
        calls.append(request)
        event = {"type": kind, "sequence_number": 0, "response": None}
        return httpx2.Response(
            200,
            text=f"event: {kind}\ndata: {json.dumps(event)}\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond), trust_env=False),
    ) as client:
        agent = Agent(name="A", model=OpenAIResponsesModel("synthetic", client))
        settings = ModelSettings(
            timeout=timeout,
            retry=ModelRetrySettings(
                max_retries=1, policy=lambda context: True, backoff={"initial_delay": 0}
            ),
        )
        result = Runner.run_streamed(agent, "go", run_config=RunConfig(model_settings=settings))
        raw = []
        with pytest.raises(ModelBehaviorError):
            async for event in result.stream_events():
                if event.type == "raw_response_event":
                    raw.append(event.data.type)
        assert raw == [kind]
        assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [False, True])
async def test_first_request_failure_survives_a_later_input_exception(conflict: bool) -> None:
    ready = asyncio.Event()

    @input_guardrail(run_in_parallel=True)
    async def check(ctx, agent, data):
        await ready.wait()
        raise RuntimeError("guard unavailable")

    def edit(call: ModelCall):
        ready.set()
        return ModelPatch(instructions="second")

    class Provider(ScriptedModel):
        async def get_response(self, *args, **kwargs):
            ready.set()
            raise ValueError("provider failed")

    writers = [
        Plugin("first", "1", before_model=lambda call: ModelPatch(instructions="first")),
        Plugin("second", "2", before_model=edit),
    ]
    config = RunConfig(
        plugins=writers if conflict else [Plugin("observer", "1")], input_guardrails=[check]
    )
    with pytest.raises(
        UserError if conflict else ValueError,
        match="first@1 and second@2" if conflict else "provider failed",
    ):
        await Runner.run(Agent(name="Test", model=Provider()), "go", run_config=config)


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("status", ["completed", "failed"])
async def test_uncopyable_usage_extras_do_not_replay_a_terminal(status: str) -> None:
    from agents import ModelBehaviorError, ModelRetrySettings, ModelSettings

    calls = []
    # Valid JSON that the adapter accepts, but deepcopy of its nested lists exceeds
    # Python's recursion limit. It is unrelated to the supported counts.
    extra: Any = None
    for _ in range(550):
        extra = [extra]

    def respond(request):
        calls.append(request)
        kind = f"response.{status}"
        body = {
            "id": "test",
            "model": "synthetic",
            "created_at": 0,
            "object": "response",
            "status": status,
            "tools": [],
            "tool_choice": "auto",
            "parallel_tool_calls": False,
            "output": [assistant_message("done").model_dump()],
            "usage": {
                "input_tokens": 4,
                "output_tokens": 2,
                "total_tokens": 6,
                "input_tokens_details": {
                    "cached_tokens": 1,
                    "cache_write_tokens": 0,
                    "extra": extra,
                },
                "output_tokens_details": {"reasoning_tokens": 0},
            },
        }
        event = {"type": kind, "sequence_number": 0, "response": body}
        return httpx2.Response(
            200,
            text=f"event: {kind}\ndata: {json.dumps(event)}\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond), trust_env=False),
    ) as client:
        agent = Agent(name="A", model=OpenAIResponsesModel("synthetic", client))
        settings = ModelSettings(
            retry=ModelRetrySettings(
                max_retries=1, policy=lambda context: True, backoff={"initial_delay": 0}
            ),
        )
        result = Runner.run_streamed(agent, "go", run_config=RunConfig(model_settings=settings))
        if status == "failed":
            with pytest.raises(ModelBehaviorError):
                async for _ in result.stream_events():
                    pass
        else:
            async for _ in result.stream_events():
                pass
            assert result.final_output == "done"
        assert len(calls) == 1
        assert result.context_wrapper.usage.total_tokens == 6
        assert result.context_wrapper.usage.input_tokens_details.cached_tokens == 1
