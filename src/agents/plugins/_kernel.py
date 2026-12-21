"""Ordered, explicit plugin installations and typed extension points."""

from __future__ import annotations

from dataclasses import InitVar, dataclass, field
from typing import Any, Generic, NoReturn, TypeVar, cast

from typing_extensions import final

from ..agent import AgentBase
from ..exceptions import UserError

PLUGIN_API_VERSION = 1


T = TypeVar("T")


@dataclass(frozen=True, eq=False)
class ExtensionPoint(Generic[T]):
    """An operation whose contributors all offer values of one fixed type.

    If the reader type depends on T in Desk[T], create the point in the desk's __init__.

    A class attribute can pass type checks and still offer a Desk[str] reader to Desk[int].

    Names identify points in diagnostics. To contribute, bind to the actual point.

    Give separate points distinct names to use them together.

    Set exclusive=True if only one plugin may contribute.
    """

    name: str
    hosts: tuple[type[AgentBase[Any]], ...] = field(default=(), kw_only=True)
    exclusive: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        object.__setattr__(self, "hosts", tuple(self.hosts))
        if not self.name.strip():
            raise UserError("Give the extension point a nonempty diagnostic name.")

    def __copy__(self) -> ExtensionPoint[T]:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> ExtensionPoint[T]:
        return self

    def __reduce__(self) -> NoReturn:
        raise TypeError(
            "Pickling an extension point would change its identity. "
            "Import the host and install your plugins in each process."
        )

    def bind(self, value: T) -> Extension:
        """Offer a value of this point's type."""
        return Extension(_point=self, _value=value)

    @final
    def matches(self, entry: Extension) -> bool:
        """Does this entry belong to this exact point?"""
        return entry._point is self

    @final
    def read(self, entry: Extension) -> T:
        """Read a declared value. Use resolve(binding) for a host's selection."""
        if not self.matches(entry):
            raise UserError(
                f"Expected an entry for {self.name!r}. "
                f"This entry belongs to a different point ({entry._point.name!r}). "
                "Bind and read with the same point. "
                "Use point.matches(entry) to skip unrelated entries."
            )
        return cast(T, entry._value)

    def resolve(self, binding: BoundPlugins) -> tuple[PluginBinding[T], ...]:
        """Read the current installation in order."""
        return tuple(
            PluginBinding(plugin, self.read(entry))
            for plugin in binding.selection.plugins
            for entry in plugin.extensions
            if self.matches(entry)
        )


@final
class Extension:
    """A contribution made with `point.bind(value)`. Use the same point to read it."""

    __slots__ = ("_point", "_value")

    def __init__(self, *, _point: ExtensionPoint[T], _value: T) -> None:
        self._point: ExtensionPoint[Any] = _point
        self._value: object = _value


@dataclass(frozen=True, eq=False, kw_only=True)
class Plugin:
    """A configured release of a trusted in-process plugin.

    Choose a stable id such as "example.library". Use version to identify your
    release. Pin api_version to the plugin API you used. Declare SDK version ranges
    in package metadata. Use requires to list plugins that must be present.
    Install only code you trust with the app's process privileges.
    """

    id: str
    version: str
    api_version: int = 1
    extensions: tuple[Extension, ...] = ()
    requires: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.id.strip() or not self.version.strip():
            raise UserError("A plugin needs a nonempty id and release version.")
        for name in ("extensions", "requires", "conflicts"):
            object.__setattr__(self, name, tuple(getattr(self, name)))


def _host_name(host: type[AgentBase[Any]]) -> str:
    return f"{host.__module__}.{host.__qualname__}"


def _validate(plugins: tuple[Plugin, ...]) -> None:
    ids: set[str] = set()
    for p in plugins:
        if p.id in ids:
            raise UserError(
                f"Plugin {p.id!r} occurs twice. Supply one version at its intended position. "
                "To upgrade, create a new PluginSet with the replacement in that position."
            )
        ids.add(p.id)
    owners: dict[str, tuple[ExtensionPoint[Any], str]] = {}
    for p in plugins:
        if p.api_version != PLUGIN_API_VERSION:
            raise UserError(
                f"Plugin {p.id!r} requires plugin API {p.api_version}. "
                f"This SDK supports {PLUGIN_API_VERSION}."
            )
        for dependency in p.requires:
            if dependency not in ids:
                raise UserError(f"Plugin {p.id!r} requires missing plugin {dependency!r}.")
        for conflict in p.conflicts:
            if conflict in ids:
                raise UserError(f"Plugin {p.id!r} conflicts with {conflict!r}.")
        for extension in p.extensions:
            point = extension._point
            if point.name in owners:
                prior, owner = owners[point.name]
                if point is not prior:
                    raise UserError(
                        f"Plugins {owner!r} and {p.id!r} use distinct points named {point.name!r}. "
                        "Bind entries for one operation to the same point object. "
                        "Give separate points distinct names."
                    )
                if point.exclusive or owner == p.id:
                    raise UserError(
                        f"Point {point.name!r} has duplicate owners {owner!r} and {p.id!r}."
                    )
            owners[point.name] = point, p.id


@final
class PluginSet:
    """Choose the plugins a host should use, in order."""

    __slots__ = ("_plugins",)

    def __init__(self, *plugins: Plugin) -> None:
        _validate(plugins)
        self._plugins = plugins

    @property
    def plugins(self) -> tuple[Plugin, ...]:
        """Read the ordered selection."""
        return self._plugins

    def with_plugins(self, *plugins: Plugin) -> PluginSet:
        """Add plugins to the end of this set."""
        return PluginSet(*self.plugins, *plugins)

    def for_agent(self, agent: AgentBase[Any]) -> BoundPlugins:
        """Use this configuration with one host."""
        return BoundPlugins(agent, self)


@final
@dataclass(frozen=True, eq=False, repr=False)
class BoundPlugins:
    """An ordered selection checked for a host.

    The app supplies its agent when it opens the display. After checking
    each point's host requirements, the display stores the selection.
    """

    agent: InitVar[AgentBase[Any]]
    selection: PluginSet

    def __post_init__(self, agent: AgentBase[Any]) -> None:
        for p in self.selection.plugins:
            for extension in p.extensions:
                point = extension._point
                if point.hosts and not isinstance(agent, point.hosts):
                    supported = ", ".join(_host_name(host) for host in point.hosts)
                    raise UserError(
                        f"Plugin {p.id!r} uses {point.name!r}, which requires {supported}. "
                        f"Received {_host_name(type(agent))}."
                    )


@dataclass(frozen=True)
class PluginBinding(Generic[T]):
    """A resolved value with its owner."""

    plugin: Plugin = field(repr=False)
    value: T = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class PluginInfo:
    """Identify the release a host uses and the points it supplies."""

    id: str
    version: str
    api_version: int
    extensions: tuple[str, ...]
    requires: tuple[str, ...]
    conflicts: tuple[str, ...]


def inspect_plugins(binding: BoundPlugins) -> tuple[PluginInfo, ...]:
    """Read release metadata without calling any extension."""
    return tuple(
        PluginInfo(
            id=p.id,
            version=p.version,
            api_version=p.api_version,
            extensions=tuple(e._point.name for e in p.extensions),
            requires=p.requires,
            conflicts=p.conflicts,
        )
        for p in binding.selection.plugins
    )
