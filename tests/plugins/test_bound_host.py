"""Two clerks can use different language packs at the same ticket desk."""

import os
import pickle
import re
import subprocess
import sys
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from textwrap import indent
from threading import Lock

import pytest

from agents import Agent, FunctionTool, RunConfig, RunHooks, Runner, RunState, UserError, handoff
from agents.decorators import tool
from agents.plugins import BoundPlugins, ExtensionPoint, Plugin, PluginSet, inspect_plugins
from agents.testing import ScriptedModel, assistant_message, function_call
from examples.basic import plugin_pickup


class TicketDesk(Agent[None]):
    pass


spell = ExtensionPoint[Callable[[str], str]]("desk.spell", hosts=(TicketDesk,))


def read_reference(host: BoundPlugins, reference: str) -> list[str]:
    return [entry.value(reference) for entry in spell.resolve(host)] or [reference]


def radio(version: str) -> Plugin:
    def say(ref: str) -> str:
        if version == "1.0":
            ref = str(int(ref))
        return " ".join({"0": "zero", "1": "one", "9": "nine"}[digit] for digit in ref)

    return Plugin(id="radio", version=version, extensions=(spell.bind(say),))


def test_one_clerk_upgrades_only_the_faulty_release() -> None:
    desk = TicketDesk("Front desk")
    screen = Plugin(id="screen", version="8", extensions=(spell.bind("-".join),))
    paper = PluginSet(screen)
    old = paper.with_plugins(radio("1.0")).for_agent(desk)
    new = paper.with_plugins(radio("1.1")).for_agent(desk)

    assert [(p.id, p.version) for p in inspect_plugins(new)] == [("screen", "8"), ("radio", "1.1")]
    assert read_reference(old, "091") == ["0-9-1", "nine one"]
    assert read_reference(new, "091") == ["0-9-1", "zero nine one"]
    assert read_reference(paper.for_agent(desk), "091") == ["0-9-1"]


@pytest.mark.asyncio
async def test_switching_languages_keeps_the_two_pending_orders_at_west() -> None:
    jobs: list[str] = []
    visits: list[Agent] = []

    def office(room: str) -> TicketDesk:
        @tool(needs_approval=True)
        def issue() -> str:
            jobs.append(room)
            return "091"

        return TicketDesk(
            "Counter",
            instructions=f"Print at {room}.",
            tools=[issue],
            tool_use_behavior="stop_on_first_tool",
        )

    east, west = office("East"), office("West")
    east.handoffs.append(handoff(west, tool_name_override="ask_west"))
    west.handoffs.append(east)
    for desk, name in ((east, "ask_west"), (west, "issue")):
        desk.model = ScriptedModel(
            [
                [function_call(name, {}, call_id=f"{name}-first")],
                [function_call(name, {}, call_id=f"{name}-second")],
            ]
        )

    class Register(RunHooks[None]):
        async def on_agent_start(self, context: object, agent: Agent) -> None:
            visits.append(agent)

    config = RunConfig(tracing_disabled=True)
    hooks = Register()

    async def order() -> str:
        pause = await Runner.run(east, "One ticket at West.", hooks=hooks, run_config=config)
        assert pause.interruptions[0].agent is west
        state = pause.to_state()
        state.approve(pause.interruptions[0])
        return state.to_string()

    async def fulfill(saved: str, clerk: BoundPlugins) -> list[str]:
        restored = await RunState.from_string(east, saved)
        sale = await Runner.run(east, restored, hooks=hooks, run_config=config)
        return read_reference(clerk, sale.final_output)

    first = await order()
    old = PluginSet(radio("1.0")).for_agent(east)
    second = await order()
    corrected = PluginSet(radio("1.1")).for_agent(east)
    assert jobs == []

    assert await fulfill(second, corrected) == ["zero nine one"]
    assert await fulfill(first, old) == ["nine one"]
    assert jobs == ["West", "West"]
    assert len(visits) == 4
    assert visits[0] is visits[2] is east
    assert visits[1] is visits[3] is west


@pytest.mark.asyncio
async def test_a_display_button_does_not_grant_the_model_a_tool() -> None:
    @dataclass(eq=False, frozen=True)
    class Panel(Plugin):
        tools: tuple[FunctionTool, ...]

    @tool
    def charge() -> None:
        pytest.fail("Only staff can press this button.")

    desk = TicketDesk("Front desk")
    model = ScriptedModel([[assistant_message("Ready.")]])
    desk.model = model
    staff = Panel(id="staff", version="4", tools=(charge,))
    display = PluginSet(staff).for_agent(desk)

    answer = await Runner.run(desk, "Collect a parcel", run_config=RunConfig(tracing_disabled=True))
    assert answer.final_output == "Ready."
    assert not model.calls[0].tools
    assert read_reference(display, "091") == ["091"]


def test_point_identity_survives_a_local_configuration_copy() -> None:
    class SharedDesk(TicketDesk):
        def __init__(self) -> None:
            super().__init__("Front desk")
            self.printer = Lock()

    screen = PluginSet(radio("1.1")).for_agent(SharedDesk())
    copied = deepcopy(screen)
    assert read_reference(copied, "091") == ["zero nine one"]

    unrelated = ExtensionPoint[str](spell.name)
    assert unrelated.resolve(copied) == ()

    with pytest.raises(TypeError, match="in each process"):
        pickle.dumps(spell)

    newcomer = Plugin(id="badge", version="1", extensions=(unrelated.bind("large"),))
    with pytest.raises(
        UserError, match="'radio' and 'badge' use distinct points named 'desk.spell'"
    ):
        copied.selection.with_plugins(newcomer)


def test_conflicting_formats_name_both_owners_before_display() -> None:
    called: list[str] = []
    format_line = ExtensionPoint[Callable[[str], None]]("desk.format", exclusive=True)
    red = Plugin(id="red", version="6", extensions=(format_line.bind(called.append),))
    large = Plugin(id="large", version="2", extensions=(format_line.bind(called.append),))
    with pytest.raises(UserError, match="'desk.format'.*'red'.*'large'"):
        PluginSet(red, large)

    assert called == []


@pytest.mark.parametrize(
    ("other", "diagnostic"),
    [
        (radio("0"), "'radio' occurs twice"),
        (
            Plugin(id="maps", version="2", requires=("station",)),
            "'maps' requires missing plugin 'station'",
        ),
        (
            Plugin(id="maps", version="2", conflicts=("radio",)),
            "'maps' conflicts with 'radio'",
        ),
        (Plugin(id="maps", version="2", api_version=21), "'maps' requires plugin API 21"),
    ],
)
def test_diagnose_release_mismatches(other: Plugin, diagnostic: str) -> None:
    with pytest.raises(UserError, match=diagnostic):
        PluginSet(radio("1.1"), other)


def test_name_the_eligible_host() -> None:
    class TicketDesk(Agent[None]):
        """An unrelated ticket desk supplied by the app."""

    with pytest.raises(UserError, match="'radio'.*'desk.spell'") as err:
        PluginSet(radio("1.1")).for_agent(TicketDesk("Switchboard"))

    assert f"requires {__name__}.TicketDesk." in str(err.value)
    assert f"Received {__name__}.{TicketDesk.__qualname__}." in str(err.value)


def test_add_the_english_pack_from_the_pickup_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Launching a file and importing it can produce two different point instances.
    assert plugin_pickup.__doc__ is not None
    pack, selection = re.findall(r"```python\n(.*?)```", plugin_pickup.__doc__, re.DOTALL)
    package = tmp_path / "pickup_english"
    package.mkdir()
    (package / "__init__.py").write_text(pack, encoding="utf-8")
    original = Path(plugin_pickup.__file__).read_text(encoding="utf-8")
    current = "    languages = PluginSet(spanish(read_back)).for_agent(desk)"
    script = tmp_path / "plugin_pickup.py"
    script.write_text(original.replace(current, indent(selection, "    ")), encoding="utf-8")
    # Make the author's package importable as the uv command in the recipe does.
    monkeypatch.setenv("PYTHONPATH", str(tmp_path), prepend=os.pathsep)
    result = subprocess.run([sys.executable, script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "Pickup code 0517",
        "Using example.pickup.es 1.0",
        "Using example.pickup.en 1.0",
        "cero cinco uno siete",
        "zero five one seven",
    ]
