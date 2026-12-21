"""Read a pickup code over the phone, digit by digit.

Run `uv run python examples/basic/plugin_pickup.py`. The scripted model needs no API key.

To try a second pack, run this command from the repository root.

    uv init --lib --python ">=3.10" --author-from none --vcs none --no-workspace ../pickup-english

Save the following reader in `../pickup-english/src/pickup_english/__init__.py`.

```python
from collections.abc import Callable

from agents.plugins import ExtensionPoint, Plugin


def english(point: ExtensionPoint[Callable[[str], str]]) -> Plugin:
    digits = "zero one two three four five six seven eight nine".split()

    def say(code: str) -> str:
        return " ".join(digits[int(d)] for d in code)

    return Plugin(id="example.pickup.en", version="1.0", extensions=(point.bind(say),))
```

In main(), replace the languages assignment. Pass the desk's point to both factories.

```python
from pickup_english import english

languages = PluginSet(spanish(read_back), english(read_back)).for_agent(desk)
```

Run the desk with your local package installed alongside it.

    uv run --with-editable ../pickup-english python examples/basic/plugin_pickup.py

After the two pack names, check for both `cero cinco uno siete` and `zero five one seven`.

To upgrade just the Spanish pack, change spanish(read_back) to spanish_repeat(read_back).

For a reader that takes an order, define `Order` in a library both the desk and pack import.

Importing `Order` from this script can make `isinstance(order, Order)` false in the pack.

If the reader type varies with `T` in `Desk[T]`, create the point in the desk's `__init__`.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Generic, TypeVar

from agents import Agent, RunConfig, Runner
from agents.decorators import tool
from agents.plugins import (
    Extension,
    ExtensionPoint,
    Plugin,
    PluginSet,
    inspect_plugins,
)
from agents.testing import ScriptedModel, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider


# A language pack can ship this function in its own package.
def spanish(point: ExtensionPoint[Callable[[str], str]]) -> Plugin:
    words = "cero uno dos tres cuatro cinco seis siete ocho nueve".split()

    def say(code: str) -> str:
        return " ".join(words[int(digit)] for digit in code)

    return Plugin(id="example.pickup.es", version="1.0", extensions=(point.bind(say),))


@tool(needs_approval=True)
def pickup_code() -> str:
    return "0517"


async def main() -> None:
    model = ScriptedModel([[function_call("pickup_code", {}, call_id="front-desk")]])
    desk = Agent[None](
        "Front desk", model=model, tools=[pickup_code], tool_use_behavior="stop_on_first_tool"
    )
    read_back = ExtensionPoint[Callable[[str], str]]("pickup.read-back")
    languages = PluginSet(spanish(read_back)).for_agent(desk)
    config = RunConfig(tracing_disabled=True)

    paused = await Runner.run(desk, "What's my pickup code?", run_config=config)
    approved = paused.to_state()
    approved.approve(paused.interruptions[0])
    result = await Runner.run(desk, approved, run_config=config)

    code = result.final_output_as(str, raise_if_incorrect_type=True)
    print(f"Pickup code {code}")
    for pack in inspect_plugins(languages):
        print(f"Using {pack.id} {pack.version}")
    for voice in read_back.resolve(languages):
        print(voice.value(code))


# An editor library can support packs from different desks.
T = TypeVar("T")


@dataclass(frozen=True)
class Editor(Generic[T]):
    """Revise the entries a host understands and keep the rest."""

    point: ExtensionPoint[T]

    def revise(self, pack: Plugin, change: Callable[[T], T]) -> tuple[Extension, ...]:
        point = self.point
        return tuple(
            point.bind(change(point.read(entry))) if point.matches(entry) else entry
            for entry in pack.extensions
        )


def spanish_repeat(point: ExtensionPoint[Callable[[str], str]]) -> Plugin:
    first = spanish(point)
    return replace(
        first,
        version="1.1",
        extensions=Editor(point).revise(
            first, lambda say: lambda code: f"{say(code)}. Repito, {say(code)}."
        ),
    )


if __name__ == "__main__":
    # Keep the offline demo from opening an HTTP client for trace export.
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
