"""Strict Enum preparation follows declared values and preserves validation boundaries."""

import enum
import json
from datetime import date
from enum import Enum, EnumMeta
from typing import Annotated

import pytest
from pydantic import AfterValidator, AliasPath, BaseModel, BeforeValidator, Field, ValidationInfo
from pydantic.types import OnErrorOmit
from pydantic_core import core_schema

from agents import RunState
from agents.decorators import tool
from agents.exceptions import ModelBehaviorError
from tests.test_function_tool_approval_arguments import run_agent, scripted_agent


class Priority(Enum):
    LOW = "low"
    HIGH = "high"


_STR_ENUM = getattr(enum, "StrEnum", None)


@pytest.mark.parametrize(
    "enum_type",
    [
        Priority,
        Enum("StringPriority", {"HIGH": "high"}, type=str),
        _STR_ENUM("NativePriority", {"HIGH": "high"}) if _STR_ENUM is not None else None,
    ],
    ids=["plain", "str-mixin", "str-enum"],
)
async def test_string_enum_variants_validate_once(enum_type):
    if enum_type is None:
        pytest.skip("StrEnum requires Python 3.11 or later")
    events = []

    def observe(value, info):
        assert value is enum_type.HIGH
        events.append(info.mode)
        return value

    async def save(priority):
        assert priority is enum_type.HIGH
        events.append("body")
        return "saved"

    save.__annotations__ = {
        "priority": Annotated[enum_type, Field(strict=True), AfterValidator(observe)]
    }
    operation = tool(save, needs_approval=True, failure_error_function=None)
    agent = scripted_agent(operation, '{"priority":"high"}')
    result = await run_agent(agent, "go")
    assert result.interruptions and events == []
    state = result.to_state()
    state.approve(state.get_interruptions()[0])
    result = await run_agent(agent, state)
    assert not result.interruptions and result.final_output == "done"
    assert events == ["python", "body"]


@pytest.mark.parametrize("mode", ["direct", "approval", "streamed"])
async def test_strict_ticket_and_python_callbacks_run_once(mode):
    events = []

    def observe(value: Priority, info: ValidationInfo) -> Priority:
        events.append(("after", value, info.mode))
        return value

    class Ticket(BaseModel, strict=True):
        priority: Annotated[Priority, AfterValidator(observe)]
        due: date

    async def policy(_ctx, _params, _call_id):
        events.append("policy")
        return False

    @tool(needs_approval=policy if mode != "direct" else False, failure_error_function=None)
    async def save(ticket: Ticket) -> str:
        events.append(("body", ticket.priority, ticket.due))
        return "saved"

    agent = scripted_agent(save, '{"ticket":{"priority":"high","due":"2026-11-01"}}')
    result = await run_agent(agent, "go", mode == "streamed")
    if mode != "direct":
        assert result.interruptions and events == []
        state = await RunState.from_string(agent, result.to_state().to_string())
        assert events == []
        state.approve(state.get_interruptions()[0])
        result = await run_agent(agent, state, mode == "streamed")
    assert not result.interruptions and result.final_output == "done"
    assert events == [
        ("after", Priority.HIGH, "python"),
        ("body", Priority.HIGH, date(2026, 11, 1)),
    ]


@pytest.mark.parametrize("arguments", [{"priority": "unknown"}, {}, {"priority": 1}])
async def test_invalid_strict_enum_input_does_not_call_missing(arguments):
    events = []

    class Setting(Enum):
        ON = "on"

        @classmethod
        def _missing_(cls, value):
            events.append("missing")
            return cls.ON

    @tool(failure_error_function=None)
    async def save(priority: Annotated[Setting, Field(strict=True)]) -> str:
        events.append("body")
        return "saved"

    with pytest.raises(ModelBehaviorError, match="Invalid JSON input"):
        await run_agent(scripted_agent(save, json.dumps(arguments)), "go")
    assert events == []


async def test_direct_and_nested_alias_sharing_keeps_raw_enum_input():
    events = []

    def observe(value):
        events.append((type(value), value))
        return value

    class Entry(BaseModel, strict=True):
        priority: Priority

    class Record(BaseModel, strict=True):
        priority: Priority = Field(validation_alias="shared")
        observed: Annotated[str, BeforeValidator(observe)] = Field(validation_alias="shared")
        entries: list[Entry]
        nested: Annotated[str, BeforeValidator(observe)] = Field(
            validation_alias=AliasPath("entries", 0, "priority")
        )

    @tool(failure_error_function=None)
    async def save(record: Record) -> str:
        events.append("body")
        return "saved"

    arguments = '{"record":{"shared":"high","entries":[{"priority":"high"}]}}'
    with pytest.raises(ModelBehaviorError, match="Invalid JSON input"):
        await run_agent(scripted_agent(save, arguments), "go")
    assert events == [(str, "high"), (str, "high")]


@pytest.mark.parametrize("convert", [False, True])
async def test_plugin_shared_inputs_preserve_plugin_owned_conversion(monkeypatch, convert):
    events = []

    class Plugin:
        def new_schema_validator(self, schema, schema_type, path, kind, config, settings):
            return (self, None, None) if path.name == "save_args" else (None, None, None)

        def on_enter(self, value, **kwargs):
            value["observed"] = value["record"]
            if convert:
                value["record"]["priority"] = Priority.HIGH

    monkeypatch.setattr("pydantic.plugin._loader.get_plugins", lambda: [Plugin()])

    def observe(value):
        events.append((type(value["priority"]), value["priority"]))
        return value

    class Record(BaseModel, strict=True):
        priority: Priority

    @tool(failure_error_function=None)
    async def save(record: Record, observed: Annotated[Record, BeforeValidator(observe)]) -> str:
        assert record.priority is observed.priority
        events.append("body")
        return "saved"

    agent = scripted_agent(save, '{"record":{"priority":"high"},"observed":{}}')
    if convert:
        result = await run_agent(agent, "go")
        assert result.final_output == "done"
        assert events == [(Priority, Priority.HIGH), "body"]
    else:
        with pytest.raises(ModelBehaviorError, match="Invalid JSON input"):
            await run_agent(agent, "go")
        assert events == [(str, "high")]


async def test_enum_union_omission_and_default_keep_existing_policy():
    class DefaultOnError:
        def __get_pydantic_core_schema__(self, source, handler):
            return core_schema.with_default_schema(
                handler(source), default=Priority.LOW, on_error="default"
            )

    seen = []

    @tool(failure_error_function=None)
    async def save(
        union: Annotated[Priority, Field(strict=True)] | str,
        omitted: list[OnErrorOmit[Annotated[Priority, Field(strict=True)]]],
        defaulted: Annotated[Priority, Field(strict=True), DefaultOnError()],
    ) -> str:
        seen.append((type(union), union, omitted, defaulted))
        return "saved"

    arguments = '{"union":"high","omitted":["high"],"defaulted":"high"}'
    await run_agent(scripted_agent(save, arguments), "go")
    assert seen == [(str, "high", [], Priority.LOW)]


@pytest.mark.parametrize("behavior", ["property", "attribute"])
@pytest.mark.parametrize("value", ["on", "enabled"])
async def test_custom_enum_value_behavior_does_not_expand_accepted_inputs(behavior, value):
    events = []

    class Setting(Enum):
        ON = "on"

        if behavior == "property":

            @property
            def value(self):
                events.append("value")
                return "enabled"
        else:

            def __getattribute__(self, name):
                if name == "value":
                    events.append("value")
                    return "enabled"
                return super().__getattribute__(name)

    @tool(failure_error_function=None)
    async def save(setting: Annotated[Setting, Field(strict=True)]) -> str:
        events.append("body")
        return "saved"

    assert save.params_json_schema["$defs"]["Setting"]["enum"] == ["enabled"]
    # Schema construction reads the custom value; invocation must leave it alone.
    assert events
    events.clear()
    with pytest.raises(ModelBehaviorError, match="Invalid JSON input"):
        await run_agent(scripted_agent(save, json.dumps({"setting": value})), "go")
    assert events == []


async def test_custom_string_enum_accessor_is_not_called_for_wire_conversion():
    events = []

    class Setting(str, Enum):
        ON = "on"

        def __getattribute__(self, name):
            events.append(("get", name))
            if name == "value":
                return "enabled"
            return super().__getattribute__(name)

    @tool(failure_error_function=None)
    async def save(setting: Annotated[Setting, Field(strict=True)]) -> str:
        events.append("body")
        return "saved"

    assert save.params_json_schema["$defs"]["Setting"]["enum"] == ["enabled"]
    # Construction observes the custom accessor; validation must leave it alone.
    assert events
    events.clear()
    with pytest.raises(ModelBehaviorError, match="Invalid JSON input"):
        await run_agent(scripted_agent(save, '{"setting":"on"}'), "go")
    assert events == []


async def test_value_alias_added_after_tool_construction_is_not_a_declared_wire_value():
    seen = []

    class Setting(Enum):
        ON = "on"

    @tool(failure_error_function=None)
    async def save(setting: Annotated[Setting, Field(strict=True)]) -> str:
        seen.append(setting)
        return "saved"

    add_value_alias = getattr(Setting.ON, "_add_value_alias_", None)
    if add_value_alias is not None:
        add_value_alias("legacy")
    else:
        # Python 3.12 equivalent of Python 3.13's _add_value_alias_ operation.
        Setting._value2member_map_["legacy"] = Setting.ON
    assert Setting("legacy") is Setting.ON
    assert save.params_json_schema["$defs"]["Setting"]["enum"] == ["on"]
    with pytest.raises(ModelBehaviorError, match="Invalid JSON input"):
        await run_agent(scripted_agent(save, '{"setting":"legacy"}'), "go")
    assert seen == []
    await run_agent(scripted_agent(save, '{"setting":"on"}'), "go")
    assert seen == [Setting.ON]


async def test_custom_enum_metaclass_is_not_called_for_wire_conversion():
    events = []

    class ObservedMeta(EnumMeta):
        def __call__(self, *args, **kwargs):
            events.append("construct")
            return super().__call__(*args, **kwargs)

    class Setting(Enum, metaclass=ObservedMeta):
        ON = "on"

    @tool(failure_error_function=None)
    async def save(setting: Annotated[Setting, Field(strict=True)]) -> str:
        events.append("body")
        return "saved"

    events.clear()
    with pytest.raises(ModelBehaviorError, match="Invalid JSON input"):
        await run_agent(scripted_agent(save, '{"setting":"on"}'), "go")
    assert events == []
