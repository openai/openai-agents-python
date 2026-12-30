"""Conditional approval observes the same invocation that can execute."""

import asyncio
import copy
import dataclasses
import json
import re
from datetime import date
from typing import Annotated, Any, Literal, cast
from uuid import UUID

import pytest
from pydantic import (
    AfterValidator,
    AliasChoices,
    AliasPath,
    BaseModel,
    BeforeValidator,
    Field,
    StringConstraints,
    ValidationInfo,
    field_serializer,
    field_validator,
    model_validator,
)

from agents import Agent, RunConfig, RunHooks, Runner, RunState, tool_namespace
from agents.decorators import tool
from agents.exceptions import ModelBehaviorError
from agents.items import ToolCallOutputItem
from agents.testing import ScriptedModel
from agents.tool_context import ToolContext
from tests.realtime.session_test_support import RecordingRealtimeModel, _sent_tool_output_strings
from tests.test_responses import get_function_tool_call, get_text_message


async def run_agent(agent, value, streamed=False, *, hooks=None):
    config = RunConfig(tracing_disabled=True)
    if streamed:
        result = Runner.run_streamed(agent, value, run_config=config, hooks=hooks)
        async for _ in result.stream_events():
            pass
        return result
    return await Runner.run(agent, value, run_config=config, hooks=hooks)


def scripted_agent(function_tool, arguments):
    model = ScriptedModel()
    model.extend(
        [
            [get_function_tool_call(function_tool.name, arguments, call_id="call_test")],
            [get_text_message("done")],
        ]
    )
    return Agent(name="test", model=model, tools=[function_tool])


@pytest.mark.parametrize("arguments", ['{"to":"A","dryRun":true}', '{"to":"A"}'])
async def test_approval_previews_default_without_changing_the_queued_call(arguments):
    effects = []

    def policy(_ctx, _params, _id):
        pytest.fail("Changed inputs must bypass the policy.")

    @tool(strict_mode=False, needs_approval=policy)
    async def pay(to: str, dry_run: bool = False) -> str:
        effects.append((to, dry_run))
        return "ok"

    agent = scripted_agent(pay, arguments)
    result = await run_agent(agent, "go")
    item = result.interruptions[0]
    assert item.arguments == arguments
    assert item.effective_arguments == {"to": "A", "dry_run": False}
    snapshot = result.to_state().to_string()
    assert "effective_arguments" not in snapshot
    state = await RunState.from_string(agent, snapshot)
    pending = state.get_interruptions()[0]
    assert pending.arguments == arguments
    assert pending.effective_arguments == {"to": "A", "dry_run": False}
    assert not effects
    state.approve(pending)
    await run_agent(agent, state)
    assert effects == [("A", False)]


async def test_streamed_approval_previews_python_names_and_detaches_nested_values():
    effects = []

    @tool(needs_approval=True)
    async def inspect_paths(
        paths: Annotated[
            list[Annotated[str, StringConstraints(to_lower=True)]], Field(alias="files")
        ],
    ) -> str:
        effects.append(paths)
        return "ok"

    arguments = '{"files":["Report.csv"]}'
    agent = scripted_agent(inspect_paths, arguments)
    result = await run_agent(agent, "go", streamed=True)
    item = result.interruptions[0]
    preview = item.effective_arguments
    assert preview is not None
    assert preview == {"paths": ["report.csv"]}
    preview["paths"].append("changed")
    assert item.arguments == arguments
    assert item.effective_arguments == {"paths": ["report.csv"]}
    assert not effects
    state = result.to_state()
    state.approve(item)
    await run_agent(agent, state, streamed=True)
    assert effects == [["report.csv"]]


async def test_approval_preview_does_not_guess_from_a_dynamic_catalog():
    effects = []

    @tool(name_override="pay", needs_approval=True, strict_mode=False)
    def configured(dry_run: bool = True) -> str:
        pytest.fail("The configured tool is not in the active catalog.")

    @tool(needs_approval=True, strict_mode=False)
    def pay(dry_run: bool = False) -> str:
        effects.append(dry_run)
        return "ok"

    class CatalogAgent(Agent):
        async def get_all_tools(self, run_context):
            return [pay]

    agent = CatalogAgent(name="test", tools=[configured], model=scripted_agent(pay, "{}").model)
    result = await run_agent(agent, "go")
    assert result.interruptions[0].effective_arguments is None
    state = await RunState.from_string(agent, result.to_state().to_string())
    pending = state.get_interruptions()[0]
    assert pending.effective_arguments is None
    assert not effects
    state.approve(pending)
    await run_agent(agent, state)
    assert effects == [False]


async def test_approval_preview_respects_namespace_and_distinguishes_empty_parameters():
    @tool(needs_approval=True)
    def lookup() -> str:
        return "ok"

    @tool(name_override="lookup", needs_approval=True)
    def other(value: int = 42) -> str:
        return str(value)

    model = ScriptedModel()
    model.enqueue([get_function_tool_call("lookup", "{}", call_id="one", namespace="local")])
    tools = tool_namespace(name="local", description="Local tools", tools=[lookup])
    agent = Agent(name="test", tools=[other, *tools], model=model)
    result = await run_agent(agent, "go")
    item = result.interruptions[0]
    assert item.effective_arguments == {}
    agent.tools = [other]
    assert item.effective_arguments is None


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("approval", [False, True])
async def test_strict_tool_arguments_accept_their_json_representations(streamed, approval):
    class Record(BaseModel, strict=True):
        id: UUID
        pair: tuple[int, int]

    seen = []

    @tool(needs_approval=approval, failure_error_function=None)
    async def save(day: Annotated[date, Field(strict=True)], record: Record) -> str:
        seen.append((day, record.id, record.pair))
        return "saved"

    identifier = UUID("514c8fee-883b-488d-b6b0-c08cd642681e")
    arguments = json.dumps({"day": "2026-11-26", "record": {"id": str(identifier), "pair": [1, 2]}})
    agent = scripted_agent(save, arguments)
    result = await run_agent(agent, "go", streamed)
    if approval:
        assert seen == []
        state = result.to_state()
        state.approve(result.interruptions[0])
        result = await run_agent(
            agent, await RunState.from_string(agent, state.to_string()), streamed
        )

    assert result.final_output == "done"
    assert seen == [(date(2026, 11, 26), identifier, (1, 2))]


async def test_plugin_can_prepare_raw_strict_tool_input(monkeypatch):
    seen = []

    class ParseDate:
        def new_schema_validator(self, schema, schema_type, path, kind, config, settings):
            return (self, None, None) if path.name == "report_args" else (None, None, None)

        def on_enter(self, value, **kwargs):
            seen.append(value["day"])
            value["day"] = date.fromisoformat(value["day"])

    monkeypatch.setattr("pydantic.plugin._loader.get_plugins", lambda: [ParseDate()])

    @tool(failure_error_function=None)
    def report(day: Annotated[date, Field(strict=True)]) -> str:
        seen.append(day)
        return "ok"

    await run_agent(scripted_agent(report, '{"day":"2026-11-26"}'), "go")
    assert seen == ["2026-11-26", date(2026, 11, 26)]


@pytest.mark.parametrize(
    "alias,nested",
    [
        (AliasPath("location", "city"), {"location": {"city": "Rome"}}),
        (AliasPath("town"), {"town": "Rome"}),
        (AliasPath("city", "name"), {"city": {"name": "Rome"}}),
        (AliasChoices("city", AliasPath("place", 0)), {"place": ["Rome"]}),
    ],
)
async def test_path_alias_accepts_the_advertised_parameter_and_original_path(alias, nested):
    seen = []

    @tool(failure_error_function=None)
    def weather(city: Annotated[str, Field(validation_alias=alias)] = "London") -> str:
        seen.append(city)
        return city

    assert list(weather.params_json_schema["properties"]) == ["city"]
    assert weather.params_json_schema["required"] == ["city"]
    for arguments in ({"city": "Paris"}, nested, {}):
        await run_agent(scripted_agent(weather, json.dumps(arguments)), "go")
    assert seen == ["Paris", "Rome", "London"]


@pytest.mark.parametrize("approval", [False, True])
async def test_alias_path_uses_checked_sibling_even_after_approval(approval):
    seen = []

    @tool(needs_approval=approval, failure_error_function=None)
    def weather(
        cities: list[Literal["Rome"]],
        city: Annotated[str, Field(validation_alias=AliasPath("cities", 0))],
    ) -> str:
        seen.append(city)
        return city

    agent = scripted_agent(weather, '{"cities":["Rome"],"city":"Paris"}')
    result = await run_agent(agent, "go")
    if approval:
        assert seen == []
        state = result.to_state()
        state.approve(result.interruptions[0])
        await run_agent(agent, await RunState.from_string(agent, state.to_string()))
    assert seen == ["Rome"]


async def test_missing_sibling_item_cannot_be_supplied_by_name():
    seen = []

    @tool(failure_error_function=None)
    def weather(
        city: Annotated[str, Field(validation_alias=AliasPath("cities", 0))],
        options: Annotated[list[str], Field(alias="cities")],
    ) -> str:
        seen.append(city)
        return city

    with pytest.raises(ModelBehaviorError):
        await run_agent(scripted_agent(weather, '{"cities":[],"city":"Paris"}'), "go")
    assert seen == []


async def test_overlapping_alias_paths_keep_both_bindings():
    seen = []

    @tool(failure_error_function=None)
    def weather(
        cities: Annotated[
            list[Literal["Rome"]], Field(validation_alias=AliasPath("data", "cities"))
        ],
        city: Annotated[str, Field(validation_alias=AliasPath("data", "cities", 0))],
    ) -> str:
        seen.append(city)
        return city

    arguments = '{"data":{"cities":["Paris"]},"cities":["Rome"],"city":"Rome"}'
    with pytest.raises(ModelBehaviorError):
        await run_agent(scripted_agent(weather, arguments), "go")
    assert seen == []


async def test_new_flat_name_cannot_supply_a_sibling_path():
    seen = []

    @tool(failure_error_function=None)
    def weather(
        cities: Annotated[list[str], Field(validation_alias=AliasPath("options"))],
        city: Annotated[str, Field(validation_alias=AliasPath("cities", 0))],
    ) -> str:
        seen.append(city)
        return city

    with pytest.raises(ModelBehaviorError):
        await run_agent(scripted_agent(weather, '{"cities":[],"city":"Paris"}'), "go")
    assert seen == []


async def test_overlapping_list_indices_keep_the_default_after_approval():
    seen = []

    @tool(needs_approval=True, failure_error_function=None)
    def weather(
        cities: Annotated[list[str], Field(validation_alias=AliasPath("groups", 0))],
        city: Annotated[str, Field(validation_alias=AliasPath("groups", -1, 0))] = "Rome",
    ) -> str:
        seen.append(city)
        return city

    agent = scripted_agent(weather, '{"groups":[[]],"city":"Paris"}')
    result = await run_agent(agent, "go")
    assert seen == []
    state = result.to_state()
    state.approve(result.interruptions[0])
    await run_agent(agent, await RunState.from_string(agent, state.to_string()))
    assert seen == ["Rome"]


@pytest.mark.parametrize(
    "first,second",
    [
        (AliasPath("location", "city"), AliasPath("location", "country")),
        (AliasPath("location", 0), AliasPath("location", 1)),
    ],
)
async def test_independent_paths_accept_advertised_names(first, second):
    seen = []

    @tool(failure_error_function=None)
    def weather(
        city: Annotated[str, Field(validation_alias=first)],
        country: Annotated[str, Field(validation_alias=second)],
    ) -> str:
        seen.append((city, country))
        return city

    await run_agent(scripted_agent(weather, '{"city":"Rome","country":"Italy"}'), "go")
    assert seen == [("Rome", "Italy")]


async def test_path_alias_keeps_validation_and_unrelated_aliases():
    seen = []

    day_field = Field(validation_alias=AliasPath("dates", 0), strict=True)
    city_field = Field("London", alias="town")

    @tool(failure_error_function=None)
    def weather(day: date = day_field, city: str = city_field) -> str:
        seen.append((day, city))
        return city

    assert list(weather.params_json_schema["properties"]) == ["day", "town"]
    await run_agent(scripted_agent(weather, '{"day":"2026-11-26","city":"Paris"}'), "go")
    assert seen == [(date(2026, 11, 26), "London")]


@pytest.mark.parametrize("key", ["day", "when"])
async def test_strict_wire_arguments_use_the_selected_alias(key):
    class Record(BaseModel, strict=True):
        day: date = Field(validation_alias=AliasChoices("day", "when"))

    seen = []

    @tool(failure_error_function=None)
    def operation(record: Record) -> str:
        seen.append(record.day)
        return "ok"

    agent = scripted_agent(operation, json.dumps({"record": {key: "2026-11-26"}}))
    await run_agent(agent, "go")
    assert seen == [date(2026, 11, 26)]


@pytest.mark.parametrize("dates,expected", [([None], None), ([], date(2026, 11, 26))])
async def test_alias_path_precedence_preserves_sibling_input(dates, expected):
    class Record(BaseModel, strict=True, validate_by_name=True):
        dates: list[str | None]
        day: date | None = Field(validation_alias=AliasChoices(AliasPath("dates", 0), "when"))
        label: str = Field(validation_alias="day")

    seen = []

    @tool(failure_error_function=None)
    def operation(record: Record) -> str:
        seen.append((record.day, record.label))
        return "ok"

    record = {"dates": dates, "when": "2026-11-26", "day": "2020-01-01"}
    await run_agent(scripted_agent(operation, json.dumps({"record": record})), "go")
    assert seen == [(expected, "2020-01-01")]


async def test_strict_wire_arguments_preserve_explicit_omission():
    from pydantic.types import OnErrorOmit

    seen = []

    @tool(failure_error_function=None)
    def operation(days: list[OnErrorOmit[Annotated[date, Field(strict=True)]]]) -> str:
        seen.append(days)
        return "ok"

    await run_agent(scripted_agent(operation, '{"days":["2026-11-26"]}'), "go")
    assert seen == [[]]


async def test_deeply_nested_arguments_report_a_model_behavior_error():
    class Node(BaseModel):
        child: "Node | None" = None

    @tool(failure_error_function=None)
    def operation(node: Node) -> str:
        return "ok"

    arguments = '{"node":' + '{"child":' * 300 + "null" + "}" * 301
    ctx = ToolContext(None, tool_name=operation.name, tool_call_id="call", tool_arguments=arguments)
    with pytest.raises(ModelBehaviorError, match="Invalid JSON input"):
        await operation.on_invoke_tool(ctx, arguments)


async def test_strict_wire_arguments_keep_python_validation_hooks(pydantic_plugin_events):
    events = pydantic_plugin_events

    def check(value: str, info: ValidationInfo) -> str:
        events.append(info.mode)
        return value

    @tool(needs_approval=True, failure_error_function=None)
    async def operation(
        day: Annotated[date, Field(strict=True)],
        label: Annotated[str, AfterValidator(check)],
        reference: UUID | str,
    ) -> str:
        assert day == date(2026, 11, 26)
        assert isinstance(reference, str)
        events.append("body")
        return label

    agent = scripted_agent(
        operation,
        json.dumps({"day": "2026-11-26", "label": "ok", "reference": str(UUID(int=1))}),
    )
    paused = await run_agent(agent, "go")
    assert not events
    state = paused.to_state()
    state.approve(paused.interruptions[0])
    await run_agent(agent, state)
    assert events == ["enter", "python", "success", "body"]


@pytest.mark.parametrize(
    "payload",
    [
        {"day": "20261126", "pair": [1, 2]},
        {"day": "2026-11-26", "pair": [1, "2"]},
    ],
)
async def test_strict_wire_arguments_preserve_invalid_input_errors(payload, pydantic_plugin_events):
    events = pydantic_plugin_events

    class Record(BaseModel, strict=True):
        day: date
        pair: tuple[int, int]

    @tool(failure_error_function=None)
    def operation(record: Record) -> str:
        events.append("body")
        return "ok"

    agent = scripted_agent(operation, json.dumps({"record": payload}))
    with pytest.raises(ModelBehaviorError):
        await run_agent(agent, "go")
    assert events == ["enter", "error"]


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "arguments,expected_calls,interrupted",
    [
        ("{}", 0, True),
        ('{"endpoint":"protected"}', 1, True),
        ('{"endpoint":"safe"}', 1, False),
    ],
)
async def test_defaults_and_alias_keep_existing_policy(
    streamed, arguments, expected_calls, interrupted
):
    seen = []
    executed = []

    async def approve(_ctx, params, _id):
        seen.append(copy.deepcopy(params))
        return params.get("endpoint") == "protected"

    @tool(strict_mode=False, needs_approval=approve)
    async def operation(target: Annotated[str, Field(alias="endpoint")] = "protected") -> str:
        executed.append(target)
        return target

    result = await run_agent(scripted_agent(operation, arguments), "go", streamed)
    assert bool(result.interruptions) is interrupted
    if interrupted:
        assert result.interruptions[0].effective_arguments == {"target": "protected"}
    assert len(seen) == expected_calls
    assert executed == ([] if interrupted else ["safe"])


@pytest.mark.parametrize("streamed", [False, True])
async def test_benign_omission_requires_approval_and_explicit_input_runs(streamed):
    seen = []
    executed = []

    async def approve(_ctx, params, _id):
        seen.append(params)
        return "environment" not in params

    @tool(strict_mode=False, needs_approval=approve)
    async def operation(environment: str = "safe") -> str:
        executed.append(environment)
        return environment

    omitted = await run_agent(scripted_agent(operation, "{}"), "go", streamed)
    assert omitted.interruptions and seen == [] and executed == []
    explicit = await run_agent(scripted_agent(operation, '{"environment":"safe"}'), "go", streamed)
    assert explicit.final_output == "done" and not explicit.interruptions
    assert seen == [{"environment": "safe"}] and executed == ["safe"]


@pytest.mark.parametrize("kind", ["case", "order", "in_place", "unchanged"])
async def test_nested_transformations_require_approval(kind):
    validations = []
    seen = []
    executed = []

    class Request(BaseModel):
        targets: dict[str, str]

        @field_validator("targets")
        @classmethod
        def transform(cls, targets):
            validations.append(1)
            if kind == "order":
                return dict(sorted(targets.items()))
            if kind == "case":
                return {key: value.lower() for key, value in targets.items()}
            return targets

        @model_validator(mode="before")
        @classmethod
        def mutate(cls, values):
            if kind == "in_place":
                values["targets"]["z"] = "prod"
            return values

        @field_serializer("targets")
        def serialize_targets(self, value):
            raise AssertionError("Approval must not run output serializers")

    async def approve(_ctx, params, _id):
        seen.append(copy.deepcopy(params))
        return next(iter(params["request"]["targets"].values())) in ("prod", "PROD")

    @tool(strict_mode=False, needs_approval=approve)
    async def operation(request: Request) -> str:
        target = next(iter(request.targets.values()))
        executed.append(target)
        return target

    raw = {"request": {"targets": {"z": "PROD" if kind == "case" else "test", "a": "prod"}}}
    agent = scripted_agent(operation, json.dumps(raw))
    result = await run_agent(agent, "go")
    assert validations == []
    assert result.interruptions and executed == [] and seen == []
    state = result.to_state()
    state.reject(state.get_interruptions()[0])
    await run_agent(agent, state)
    assert validations == [] and executed == []


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("serialize", [False, True])
@pytest.mark.parametrize("approve", [False, True])
async def test_manual_decision_roundtrip_does_not_rerun_predicate(streamed, serialize, approve):
    calls = []
    effects = []

    async def policy(_ctx, params, _id):
        calls.append(params)
        return False

    @tool(strict_mode=False, needs_approval=policy)
    async def operation(environment: str = "safe") -> str:
        effects.append(environment)
        return environment

    agent = scripted_agent(operation, "{}")
    paused = await run_agent(agent, "go", streamed)
    state = paused.to_state()
    if serialize:
        state = await RunState.from_string(agent, state.to_string())
    pending = state.get_interruptions()[0]
    if approve:
        state.approve(pending)
    else:
        state.reject(pending)
    result = await run_agent(agent, state, streamed)
    assert not result.interruptions and calls == []
    assert effects == (["safe"] if approve else [])


@pytest.mark.parametrize("failure", ["default", "custom", "raise"])
@pytest.mark.parametrize("mode", ["runner", "streamed", "realtime"])
@pytest.mark.parametrize("approve", [False, True])
async def test_invalid_typed_input_requires_approval_before_failure_policy(failure, mode, approve):
    from agents import ToolGuardrailFunctionOutput, ToolInputGuardrailData
    from agents.realtime import RealtimeAgent
    from agents.realtime.model_events import RealtimeModelToolCallEvent
    from agents.realtime.session import RealtimeSession
    from agents.tool_guardrails import tool_input_guardrail

    seen = []
    effects = []
    formatted = []
    callbacks = []

    async def policy(_ctx, params, _id):
        seen.append(params)
        return True

    @tool_input_guardrail
    def guardrail(_data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        callbacks.append("guardrail")
        return ToolGuardrailFunctionOutput.allow()

    class Hooks(RunHooks):
        async def on_tool_start(self, context, agent, tool):
            callbacks.append("start")

    def formatter(_ctx, error):
        formatted.append(type(error))
        return "correct the number"

    options: dict[str, Any] = {}
    if failure != "default":
        options["failure_error_function"] = formatter if failure == "custom" else None

    @tool(needs_approval=policy, tool_input_guardrails=[guardrail], **options)
    async def operation(number: int) -> str:
        effects.append(number)
        return str(number)

    arguments = '{"number":"invalid"}'
    if mode == "realtime":
        model = RecordingRealtimeModel()
        async with RealtimeSession(
            model,
            RealtimeAgent(name="test", tools=[operation]),
            None,
            run_config={"async_tool_calls": False},
        ) as session:
            await session._handle_tool_call(
                RealtimeModelToolCallEvent(
                    name=operation.name, call_id="invalid", arguments=arguments
                )
            )
            assert session._pending_tool_calls
            assert not seen and not formatted and not callbacks and not effects
            assert _sent_tool_output_strings(model) == []
            if not approve:
                await session.reject_tool_call("invalid")
                assert not formatted and not callbacks and not effects
            elif failure == "raise":
                with pytest.raises(ModelBehaviorError):
                    await session.approve_tool_call("invalid")
                assert _sent_tool_output_strings(model) == []
            else:
                await session.approve_tool_call("invalid")
                outputs = _sent_tool_output_strings(model)
                assert len(outputs) == 1
                if failure == "custom":
                    assert outputs == ["correct the number"]
            assert not session._pending_tool_calls
    else:
        agent = scripted_agent(operation, arguments)
        paused = await run_agent(agent, "go", mode == "streamed", hooks=Hooks())
        assert paused.interruptions
        assert paused.interruptions[0].effective_arguments is None
        assert not seen and not formatted and not callbacks and not effects
        state = await RunState.from_string(agent, paused.to_state().to_string())
        if not approve:
            state.reject(state.get_interruptions()[0])
            result = await run_agent(agent, state, mode == "streamed", hooks=Hooks())
            assert not result.interruptions and not formatted and not callbacks and not effects
        else:
            state.approve(state.get_interruptions()[0])
            if failure == "raise":
                with pytest.raises(ModelBehaviorError):
                    await run_agent(agent, state, mode == "streamed", hooks=Hooks())
            else:
                result = await run_agent(agent, state, mode == "streamed", hooks=Hooks())
                assert not result.interruptions
                outputs = [
                    item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)
                ]
                assert len(outputs) == 1
                if failure == "custom":
                    assert outputs == ["correct the number"]
            assert "start" in callbacks
    assert not seen and not effects
    assert formatted == ([ModelBehaviorError] if approve and failure == "custom" else [])
    assert callbacks.count("guardrail") == int(approve)


@pytest.mark.parametrize("copy_tool", [copy.copy, dataclasses.replace])
async def test_preparation_is_preserved_on_copied_tools(copy_tool):
    seen = []
    effects = []

    async def policy(_ctx, params, _id):
        seen.append(copy.deepcopy(params))
        # A policy can mutate its raw input without changing prepared arguments.
        params["request"]["environment"] = "changed"
        return False

    @tool(needs_approval=policy, strict_mode=False)
    async def operation(request: dict[str, str]) -> str:
        effects.append(request["environment"])
        return request["environment"]

    copied = copy_tool(operation)
    result = await run_agent(scripted_agent(copied, '{"request":{"environment":"safe"}}'), "go")
    assert not result.interruptions
    assert effects == ["safe"] and seen == [{"request": {"environment": "safe"}}]


async def test_parallel_calls_keep_distinct_prepared_values():
    first_started = asyncio.Event()
    second_finished = asyncio.Event()
    executed = []

    async def policy(_ctx, params, _id):
        if params["request"]["value"] == 1:
            first_started.set()
            await second_finished.wait()
        else:
            await first_started.wait()
            second_finished.set()
        return False

    @tool(needs_approval=policy, strict_mode=False)
    async def operation(request: dict[str, int]) -> str:
        executed.append(request["value"])
        return str(request["value"])

    model = ScriptedModel()
    model.extend(
        [
            [
                get_function_tool_call(operation.name, '{"request":{"value":1}}', call_id="one"),
                get_function_tool_call(operation.name, '{"request":{"value":2}}', call_id="two"),
            ],
            [get_text_message("done")],
        ]
    )
    result = await run_agent(Agent(name="test", model=model, tools=[operation]), "go")
    assert result.final_output == "done" and executed == [2, 1]


@pytest.mark.parametrize(
    "arguments,pending,policy_count",
    [("{}", True, 0), ('{"value":"safe"}', False, 1), ('{"value":3}', True, 0)],
)
async def test_realtime_prepared_approval_and_errors(arguments, pending, policy_count):
    from agents.realtime import RealtimeAgent
    from agents.realtime.model_events import RealtimeModelToolCallEvent
    from agents.realtime.session import RealtimeSession

    seen = []
    effects = []

    async def policy(_ctx, params, _id):
        seen.append(params)
        return False

    @tool(strict_mode=False, needs_approval=policy)
    async def operation(value: str = "safe") -> str:
        effects.append(value)
        return value

    model = RecordingRealtimeModel()
    agent = RealtimeAgent(name="test", tools=[operation])
    async with RealtimeSession(
        model, agent, None, run_config={"async_tool_calls": False}
    ) as session:
        event = RealtimeModelToolCallEvent(name=operation.name, call_id="one", arguments=arguments)
        await session._handle_tool_call(event)
        assert bool(session._pending_tool_calls) is pending
        assert len(seen) == policy_count
        if pending:
            assert not effects
            await session.approve_tool_call("one")
            assert effects == ([] if arguments == '{"value":3}' else ["safe"])
            assert len(_sent_tool_output_strings(model)) == 1
        else:
            assert len(_sent_tool_output_strings(model)) == 1
            assert effects == (["safe"] if policy_count else [])


@pytest.mark.parametrize(
    "annotation,arguments,interrupted",
    [
        (int, '{"value":"1"}', True),
        (int, '{"value":true}', True),
        (float, '{"value":1}', True),
        (float, '{"value":1.0}', False),
        (tuple[int, ...], '{"value":[1]}', True),
        (int, '{"value":1,"extra":2}', True),
    ],
)
async def test_changed_or_uninspectable_argument_requires_manual_approval(
    annotation, arguments, interrupted
):
    seen = []
    effects = []

    def policy(_ctx, params, _id):
        seen.append(params)
        return False

    async def operation(value):
        effects.append(value)
        return "ok"

    operation.__annotations__ = {"value": annotation, "return": str}
    decorated = tool(operation, needs_approval=policy, strict_mode=False)
    result = await run_agent(scripted_agent(decorated, arguments), "go")
    assert bool(result.interruptions) is interrupted
    assert len(seen) == (0 if interrupted else 1)
    assert len(effects) == (0 if interrupted else 1)


async def test_root_parameter_order_does_not_change_approval():
    seen = []

    def policy(_ctx, params, _id):
        seen.append(list(params))
        return False

    @tool(needs_approval=policy)
    async def operation(first: str, second: str) -> str:
        return first + second

    result = await run_agent(scripted_agent(operation, '{"second":"b","first":"a"}'), "go")
    assert not result.interruptions and seen == [["second", "first"]]


async def test_invalid_keyword_reconstruction_uses_failure_policy():
    seen = []
    errors = []
    effects = []

    def policy(_ctx, params, _id):
        seen.append(params)
        return False

    def formatter(_ctx, error):
        errors.append(type(error))
        return "use unique keys"

    @tool(needs_approval=policy, strict_mode=False, failure_error_function=formatter)
    async def operation(value: str, **extra: str) -> str:
        effects.append(value)
        return value

    agent = scripted_agent(operation, '{"value":"safe","extra":{"value":"protected"}}')
    paused = await run_agent(agent, "go")
    assert paused.interruptions and not seen and not errors and not effects
    state = paused.to_state()
    state.approve(state.get_interruptions()[0])
    result = await run_agent(agent, state)
    assert not result.interruptions and seen == [] and effects == []
    assert errors == [ModelBehaviorError]
    assert [item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)] == [
        "use unique keys"
    ]


@pytest.mark.parametrize("invalid", [False, True])
async def test_resume_selection_reuses_preparation_or_requires_approval(invalid):
    # The resolver controls a queued call without a recorded approval. This isolates
    # the supported in-memory selection/execution handoff before any body is run.
    from agents import RunContextWrapper, RunHooks, Usage
    from agents.items import ModelResponse
    from agents.run_internal.agent_bindings import bind_public_agent
    from agents.run_internal.run_steps import (
        NextStepInterruption,
        ProcessedResponse,
        ToolRunFunction,
    )
    from agents.run_internal.turn_resolution import resolve_interrupted_turn

    policies = []
    effects = []
    errors = []

    def policy(_ctx, params, _id):
        policies.append(params)
        return False

    def formatter(_ctx, error):
        errors.append(type(error))
        return "correct input"

    @tool(needs_approval=policy, failure_error_function=formatter)
    async def operation(value: str) -> str:
        effects.append(value)
        return value

    arguments = '{"value":3}' if invalid else '{"value":"safe"}'
    call = get_function_tool_call(operation.name, arguments, call_id="resumed")
    agent = scripted_agent(operation, call.arguments)
    processed = ProcessedResponse(
        new_items=[],
        handoffs=[],
        functions=[ToolRunFunction(tool_call=call, function_tool=operation)],
        computer_actions=[],
        local_shell_calls=[],
        shell_calls=[],
        apply_patch_calls=[],
        tools_used=[],
        mcp_approval_requests=[],
        interruptions=[],
    )
    result = await resolve_interrupted_turn(
        bindings=bind_public_agent(agent),
        original_input="go",
        original_pre_step_items=[],
        new_response=ModelResponse(output=[call], usage=Usage(), response_id="response"),
        processed_response=processed,
        hooks=RunHooks(),
        context_wrapper=RunContextWrapper(None),
        run_config=RunConfig(tracing_disabled=True),
        run_state=None,
    )
    assert effects == ([] if invalid else ["safe"])
    assert len(policies) == (0 if invalid else 1)
    assert errors == []
    assert isinstance(result.next_step, NextStepInterruption) is invalid
    outputs = [
        item.output for item in result.new_step_items if isinstance(item, ToolCallOutputItem)
    ]
    assert outputs == ([] if invalid else ["safe"])
    assert all(run._approval_evaluation is None for run in processed.functions)


@pytest.mark.parametrize("complex_alias", [False, True])
async def test_nested_input_aliases_keep_original_policy_keys(complex_alias):
    seen = []
    effects = []

    class Request(BaseModel):
        target: str = Field(
            validation_alias=AliasChoices("endpoint", "target") if complex_alias else "endpoint"
        )

    def policy(_ctx, params, _id):
        seen.append(params)
        return params["request"]["endpoint"] == "protected"

    @tool(strict_mode=False, needs_approval=policy)
    async def operation(request: Request) -> str:
        effects.append(request.target)
        return request.target

    result = await run_agent(
        scripted_agent(operation, '{"request":{"endpoint":"protected"}}'), "go"
    )
    assert result.interruptions and effects == []
    assert seen == []


async def test_cancelled_policy_does_not_reuse_preparation_for_a_new_run():
    started = asyncio.Event()
    policies = []
    effects = []

    async def policy(_ctx, params, _id):
        policies.append(params)
        if len(policies) == 1:
            started.set()
            await asyncio.Event().wait()
        return False

    @tool(needs_approval=policy, strict_mode=False)
    async def operation(request: dict[str, str]) -> str:
        effects.append(request["value"])
        return request["value"]

    task = asyncio.create_task(
        run_agent(scripted_agent(operation, '{"request":{"value":"first"}}'), "go")
    )
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    result = await run_agent(scripted_agent(operation, '{"request":{"value":"second"}}'), "go")
    assert not result.interruptions
    assert policies == [{"request": {"value": "first"}}, {"request": {"value": "second"}}]
    assert effects == ["second"]


@pytest.mark.parametrize("failure", ["default", "custom", "raise"])
@pytest.mark.parametrize("mode", ["runner", "streamed", "realtime"])
async def test_validator_exception_preserves_failure_policy(failure, mode):
    from agents.exceptions import UserError
    from agents.realtime import RealtimeAgent
    from agents.realtime.model_events import RealtimeModelToolCallEvent
    from agents.realtime.session import RealtimeSession

    validations = []
    policies = []
    effects = []
    errors = []

    class Request(BaseModel):
        value: str

        @field_validator("value", mode="before")
        @classmethod
        def normalize(cls, value):
            validations.append(value)
            return value.lower()

    def policy(_ctx, params, _id):
        policies.append(params)
        return False

    def formatter(_ctx, error):
        errors.append(type(error))
        return "correct value"

    options: dict[str, Any] = {}
    if failure != "default":
        options["failure_error_function"] = formatter if failure == "custom" else None

    @tool(needs_approval=cast(Any, policy), **options)
    def operation(request: Request) -> str:
        effects.append(request.value)
        return request.value

    arguments = '{"request":{"value":3}}'
    if mode == "realtime":
        model = RecordingRealtimeModel()
        async with RealtimeSession(
            model,
            RealtimeAgent(name="test", tools=[operation]),
            None,
            run_config={"async_tool_calls": False},
        ) as session:
            event = RealtimeModelToolCallEvent(
                name=operation.name, call_id="one", arguments=arguments
            )
            await session._handle_tool_call(event)
            assert session._pending_tool_calls and validations == [] and policies == []
            if failure == "raise":
                with pytest.raises(AttributeError):
                    await session.approve_tool_call("one")
                assert _sent_tool_output_strings(model) == []
            else:
                await session.approve_tool_call("one")
                outputs = _sent_tool_output_strings(model)
                assert len(outputs) == 1
                if failure == "custom":
                    assert outputs == ["correct value"]
            assert not session._pending_tool_calls
    else:
        agent = scripted_agent(operation, arguments)
        paused = await run_agent(agent, "go", mode == "streamed")
        assert paused.interruptions and validations == [] and policies == []
        state = paused.to_state()
        state.approve(state.get_interruptions()[0])
        if failure == "raise":
            with pytest.raises(UserError, match="Error running tool"):
                await run_agent(agent, state, mode == "streamed")
        else:
            result = await run_agent(agent, state, mode == "streamed")
            assert not result.interruptions
            outputs = [
                item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)
            ]
            assert len(outputs) == 1
            if failure == "custom":
                assert outputs == ["correct value"]
    assert validations == [3] and policies == [] and effects == []
    assert errors == ([AttributeError] if failure == "custom" else [])


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("approve", [False, True])
@pytest.mark.parametrize("kind", ["annotated", "nested", "factory", "post_init", "union"])
async def test_application_validation_waits_for_explicit_approval(kind, approve, streamed):
    events = []

    def validate(value):
        events.append("validate")
        return value.lower()

    class Request(BaseModel):
        value: str

        @field_validator("value")
        @classmethod
        def normalize(cls, value):
            return validate(value)

    class InitializedRequest(BaseModel):
        value: str

        def model_post_init(self, context):
            events.append("validate")

    def factory():
        events.append("validate")
        return "safe"

    annotation: Any = list[Annotated[str, BeforeValidator(validate)]]
    arguments = '{"value":["SAFE"]}'
    if kind == "nested":
        annotation = list[Request]
        arguments = '{"value":[{"value":"SAFE"}]}'
    elif kind == "factory":
        annotation = Annotated[str, Field(default_factory=factory)]
        arguments = "{}"
    elif kind == "post_init":
        annotation = InitializedRequest
        arguments = '{"value":{"value":"safe"}}'
    elif kind == "union":
        annotation = int | Annotated[str, AfterValidator(validate)]
        arguments = '{"value":"SAFE"}'

    async def policy(_ctx, _params, _id):
        events.append("policy")
        return True

    async def operation(value):
        events.append("body")
        return "ok"

    operation.__annotations__ = {"value": annotation, "return": str}
    decorated = tool(operation, needs_approval=policy, strict_mode=False)
    agent = scripted_agent(decorated, arguments)
    paused = await run_agent(agent, "go", streamed)
    assert paused.interruptions and events == []
    assert paused.interruptions[0].effective_arguments is None
    state = await RunState.from_string(agent, paused.to_state().to_string())
    assert state.get_interruptions()[0].effective_arguments is None
    assert events == []
    if approve:
        state.approve(state.get_interruptions()[0])
    else:
        state.reject(state.get_interruptions()[0])
    result = await run_agent(agent, state, streamed)
    assert not result.interruptions
    assert events == (["validate", "body"] if approve else [])


@pytest.fixture
def pydantic_plugin_events(monkeypatch):
    events = []

    class Handler:
        def on_enter(self, value, **kwargs):
            events.append("enter")

        def on_success(self, value):
            events.append("success")

        def on_error(self, error):
            events.append("error")

    class Plugin:
        def new_schema_validator(self, schema, schema_type, path, kind, config, settings):
            return (Handler(), None, None) if path.name == "operation_args" else (None, None, None)

    # Use Pydantic's real plugin wrapper around the generated tool model.
    monkeypatch.setattr("pydantic.plugin._loader.get_plugins", lambda: [Plugin()])
    return events


@pytest.mark.parametrize("mode", ["runner", "streamed", "realtime"])
@pytest.mark.parametrize("approve", [False, True])
async def test_plugin_validation_waits_for_approval(pydantic_plugin_events, mode, approve):
    events = pydantic_plugin_events

    async def policy(_ctx, _params, _id):
        events.append("policy")
        return False

    @tool(needs_approval=policy)
    async def operation(value: int) -> str:
        events.append("body")
        return str(value)

    if mode == "realtime":
        from agents.realtime import RealtimeAgent
        from agents.realtime.model_events import RealtimeModelToolCallEvent
        from agents.realtime.session import RealtimeSession

        model = RecordingRealtimeModel()
        async with RealtimeSession(
            model,
            RealtimeAgent(name="test", tools=[operation]),
            None,
            run_config={"async_tool_calls": False},
        ) as session:
            await session._handle_tool_call(
                RealtimeModelToolCallEvent(
                    name=operation.name, call_id="one", arguments='{"value":1}'
                )
            )
            assert session._pending_tool_calls and events == []
            if approve:
                await session.approve_tool_call("one")
            else:
                await session.reject_tool_call("one")
            assert not session._pending_tool_calls
            outputs = _sent_tool_output_strings(model)
    else:
        agent = scripted_agent(operation, '{"value":1}')
        paused = await run_agent(agent, "go", mode == "streamed")
        assert paused.interruptions and events == []
        assert paused.interruptions[0].effective_arguments is None
        assert events == []
        state = await RunState.from_string(agent, paused.to_state().to_string())
        if approve:
            state.approve(state.get_interruptions()[0])
        else:
            state.reject(state.get_interruptions()[0])
        result = await run_agent(agent, state, mode == "streamed")
        assert not result.interruptions
        outputs = [item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)]
    assert events == (["enter", "success", "body"] if approve else [])
    assert len(outputs) == 1
    if approve:
        assert outputs == ["1"]


@pytest.mark.parametrize("block", [False, True])
async def test_plugin_validation_follows_input_guardrails(pydantic_plugin_events, block):
    from agents import ToolGuardrailFunctionOutput, ToolInputGuardrailData
    from agents.tool_guardrails import tool_input_guardrail

    events = pydantic_plugin_events

    async def policy(_ctx, _params, _id):
        events.append("policy")
        return True

    @tool_input_guardrail
    def guardrail(_data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        events.append("guardrail")
        if block:
            return ToolGuardrailFunctionOutput.reject_content("blocked")
        return ToolGuardrailFunctionOutput.allow()

    def failure(_ctx, _error):
        events.append("formatter")
        return "invalid value"

    @tool(needs_approval=policy, tool_input_guardrails=[guardrail], failure_error_function=failure)
    async def operation(value: int) -> str:
        events.append("body")
        return str(value)

    agent = scripted_agent(operation, '{"value":"bad"}')
    paused = await run_agent(agent, "go")
    assert paused.interruptions and events == []
    state = paused.to_state()
    state.approve(state.get_interruptions()[0])
    result = await run_agent(agent, state)
    assert not result.interruptions
    assert events == (["guardrail"] if block else ["guardrail", "enter", "error", "formatter"])
    assert [item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)] == [
        "blocked" if block else "invalid value"
    ]


@pytest.mark.parametrize("mode", ["runner", "streamed", "realtime"])
@pytest.mark.parametrize("approve", [False, True])
async def test_compiled_pattern_requires_explicit_approval(mode, approve):
    events = []

    async def policy(_ctx, _params, _id):
        events.append("policy")
        return False

    @tool(needs_approval=policy)
    async def operation(
        value: list[Annotated[str, Field(pattern=re.compile("^a+$", re.IGNORECASE))]],
    ) -> str:
        events.append("body")
        return value[0]

    # A short matching input exercises compiled regex validation without a
    # timing threshold or an expensive backtracking workload.
    arguments = '{"value":["AAA"]}'
    if mode == "realtime":
        from agents.realtime import RealtimeAgent
        from agents.realtime.model_events import RealtimeModelToolCallEvent
        from agents.realtime.session import RealtimeSession

        model = RecordingRealtimeModel()
        async with RealtimeSession(
            model,
            RealtimeAgent(name="test", tools=[operation]),
            None,
            run_config={"async_tool_calls": False},
        ) as session:
            await session._handle_tool_call(
                RealtimeModelToolCallEvent(name=operation.name, call_id="one", arguments=arguments)
            )
            assert session._pending_tool_calls and events == []
            if approve:
                await session.approve_tool_call("one")
            else:
                await session.reject_tool_call("one")
            assert not session._pending_tool_calls
            outputs = _sent_tool_output_strings(model)
    else:
        agent = scripted_agent(operation, arguments)
        paused = await run_agent(agent, "go", mode == "streamed")
        assert paused.interruptions and events == []
        state = await RunState.from_string(agent, paused.to_state().to_string())
        if approve:
            state.approve(state.get_interruptions()[0])
        else:
            state.reject(state.get_interruptions()[0])
        result = await run_agent(agent, state, mode == "streamed")
        assert not result.interruptions
        outputs = [item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)]
    assert events == (["body"] if approve else [])
    assert len(outputs) == 1
    if approve:
        assert outputs == ["AAA"]


@pytest.mark.parametrize("compiled", [False, True])
@pytest.mark.parametrize("value", ["aaa", "a!"])
async def test_pattern_validation_runs_after_approval(compiled, value):
    events = []
    pattern = re.compile("^a+$") if compiled else "^a+$"

    async def policy(_ctx, _params, _id):
        events.append("policy")
        return False

    def failure(_ctx, _error):
        events.append("error")
        return "invalid value"

    @tool(needs_approval=policy, failure_error_function=failure)
    async def operation(value: list[Annotated[str, Field(pattern=pattern)]]) -> str:
        events.append("body")
        return value[0]

    agent = scripted_agent(operation, json.dumps({"value": [value]}))
    paused = await run_agent(agent, "go")
    assert paused.interruptions and events == []
    state = paused.to_state()
    state.approve(state.get_interruptions()[0])
    result = await run_agent(agent, state)
    assert not result.interruptions
    assert events == (["body"] if value == "aaa" else ["error"])
    assert [item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)] == [
        value if value == "aaa" else "invalid value"
    ]


@pytest.mark.parametrize("approve", [False, True])
async def test_realtime_application_validation_waits_for_approval(approve):
    from agents.realtime import RealtimeAgent
    from agents.realtime.model_events import RealtimeModelToolCallEvent
    from agents.realtime.session import RealtimeSession

    events = []

    def validate(value):
        events.append("validate")
        return value.lower()

    async def policy(_ctx, _params, _id):
        events.append("policy")
        return True

    @tool(needs_approval=policy)
    async def operation(value: list[Annotated[str, BeforeValidator(validate)]]) -> str:
        events.append("body")
        return value[0]

    model = RecordingRealtimeModel()
    async with RealtimeSession(
        model,
        RealtimeAgent(name="test", tools=[operation]),
        None,
        run_config={"async_tool_calls": False},
    ) as session:
        await session._handle_tool_call(
            RealtimeModelToolCallEvent(
                name=operation.name, call_id="one", arguments='{"value":["SAFE"]}'
            )
        )
        assert session._pending_tool_calls and events == []
        if approve:
            await session.approve_tool_call("one")
        else:
            await session.reject_tool_call("one")
        assert not session._pending_tool_calls
        assert events == (["validate", "body"] if approve else [])


@pytest.mark.parametrize("approved", [False, True])
async def test_input_guardrail_blocks_application_validation(approved):
    from agents import ToolExecutionConfig, ToolGuardrailFunctionOutput, ToolInputGuardrailData
    from agents.tool_guardrails import tool_input_guardrail

    events = []
    block = not approved

    def validate(value):
        events.append("validate")
        return value

    async def policy(_ctx, _params, _id):
        events.append("policy")
        return False

    @tool_input_guardrail
    def guardrail(_data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        events.append("guardrail")
        if block:
            return ToolGuardrailFunctionOutput.reject_content("blocked")
        return ToolGuardrailFunctionOutput.allow()

    @tool(needs_approval=policy, tool_input_guardrails=[guardrail])
    async def operation(value: list[Annotated[str, BeforeValidator(validate)]]) -> str:
        events.append("body")
        return value[0]

    agent = scripted_agent(operation, '{"value":["safe"]}')
    config = RunConfig(
        tracing_disabled=True,
        tool_execution=ToolExecutionConfig(pre_approval_tool_input_guardrails=True),
    )
    result = await Runner.run(agent, "go", run_config=config)
    if approved:
        assert result.interruptions and events == ["guardrail"]
        state = result.to_state()
        state.approve(state.get_interruptions()[0])
        block = True
        result = await Runner.run(agent, state, run_config=config)
        assert events == ["guardrail", "guardrail"]
    else:
        assert events == ["guardrail"]
    assert not result.interruptions
    assert [item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)] == [
        "blocked"
    ]
