# pyright: reportArgumentType=true, reportUnnecessaryTypeIgnoreComment=true
from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, TypeVar

import pytest
from typing_extensions import assert_type

from agents import Agent, UserError
from agents.plugins import Extension, ExtensionPoint, Plugin, PluginSet
from examples.basic.plugin_pickup import Editor

Reader = Callable[[str], str]
read_code = ExtensionPoint[Reader]("codes.read")
lamp = ExtensionPoint[str]("codes.lamp")

T = TypeVar("T")


def supply(point: ExtensionPoint[T], value: T) -> Extension:
    return point.bind(value)


if TYPE_CHECKING:

    def locker(number: int) -> str:
        return f"Locker {number:04d}"

    Plugin(
        id="kiosk",
        version="1",
        extensions=(
            supply(read_code, locker),  # type: ignore[misc]
            Extension(read_code, lambda code: locker(code)),  # type: ignore[call-arg]
            read_code.bind(lambda code: locker(code)),  # type: ignore[arg-type]
        ),
    )


def repeat(reader: Reader) -> Reader:
    return lambda code: f"{reader(code)}. Again, {reader(code)}."


def test_update_the_reader_in_a_multi_feature_plugin() -> None:
    class Kiosk:
        indicator = lamp.bind

        def open(self, color: str) -> Plugin:
            return Plugin(
                id="kiosk",
                version="1",
                extensions=(supply(read_code, " ".join), self.indicator(value=color)),
            )

    original = Kiosk().open("green")
    editor = Editor(read_code)
    upgrade = Plugin(id="kiosk", version="2", extensions=editor.revise(original, repeat))

    if TYPE_CHECKING:
        editor.revise(original, lambda _: lambda code: locker(code))  # type: ignore[arg-type]

    reader = assert_type(read_code.read(upgrade.extensions[0]), Reader)
    if TYPE_CHECKING:
        reader(17)  # type: ignore[arg-type]

    agent = Agent[None]("Departures")
    for plugin, expected in (
        (original, "0 5 1 7"),
        (upgrade, "0 5 1 7. Again, 0 5 1 7."),
    ):
        installed = PluginSet(plugin).for_agent(agent)
        assert lamp.resolve(installed)[0].value == "green"
        assert read_code.resolve(installed)[0].value("0517") == expected


def test_read_an_empty_value_only_through_its_own_point() -> None:
    last_pickup = ExtensionPoint[Reader | None]("codes.last_pickup")
    offer = last_pickup.bind(None)
    assert last_pickup.matches(offer)
    assert last_pickup.read(offer) is None

    other = ExtensionPoint[Reader]("codes.last_pickup")
    assert not other.matches(offer)
    with pytest.raises(UserError, match=r"codes\.last_pickup"):
        other.read(offer)


def test_each_desk_receives_the_reader_for_its_context() -> None:
    class Desk(Agent[T]):
        def __init__(self, name: str) -> None:
            super().__init__(name)
            self.reader = ExtensionPoint[Callable[[T], str]](f"{name}.reader")

    codes = Desk[str]("pickup")
    rooms = Desk[int]("rooms")
    packs = PluginSet(
        Plugin(id="spell", version="1", extensions=(codes.reader.bind(" ".join),)),
        Plugin(id="sign", version="2", extensions=(rooms.reader.bind(lambda n: f"Room {n:02d}"),)),
    )
    (code,) = codes.reader.resolve(packs.for_agent(codes))
    (room,) = rooms.reader.resolve(packs.for_agent(rooms))
    assert_type(code.value, Reader)
    assert_type(room.value, Callable[[int], str])
    assert code.value("0517") == "0 5 1 7"
    assert room.value(4) == "Room 04"
