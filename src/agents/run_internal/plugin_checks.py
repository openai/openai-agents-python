"""Carry the buyer's required checks along the selected delegation path."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from functools import wraps
from types import MemberDescriptorType
from typing import TYPE_CHECKING, Any, NoReturn, Protocol, TypeVar, cast

from .._plugin_state import HandoffAgentRef, RequiredCheck
from ..exceptions import (
    PluginConflictError,
    PluginError,
    _detach_data_redacted_error_traceback,
    _raise_data_redacted_error,
)
from ..plugins import _CHECK_HOOKS
from .plugin_scope import plugin_failure

if TYPE_CHECKING:
    from contextlib import ExitStack

    from ..agent import Agent
    from ..plugins import PluginEntry
    from ..run_config import RunConfig
    from ..run_state import RunState
    from .plugins import InheritedPlugins, InstalledPlugin


INITIAL_CHECKPOINT = object()
UNFINISHED_REVIEW = (
    "This order doesn't contain the response that needs tool review. "
    "If Runner is still working, wait and save its result. "
    "If it stopped, confirm which actions the service completed. Don't replay an older snapshot."
)


class _Order(Protocol):
    @property
    def _review_checkpoint(self) -> object | None:
        """None while the order cannot represent a confirmed review."""
        ...


_Snapshot = TypeVar("_Snapshot", bound=Callable[..., Any])


def checked_snapshot(method: _Snapshot) -> _Snapshot:
    """An archive thread can overlap a decision or the commit of its response."""

    @wraps(method)
    def copy_order(self: _Order, *args: Any, **kwargs: Any) -> Any:
        checkpoint: object | None = None
        result: Any = None
        try:
            checkpoint = self._review_checkpoint
            if checkpoint is None:
                error = PluginError(UNFINISHED_REVIEW)
            else:
                result = method(self, *args, **kwargs)
                if self._review_checkpoint is checkpoint:
                    return result
                error = PluginError(
                    "The tool review changed while saving. Use the state from the latest result."
                )
        except PluginError as exc:
            # A nested snapshot can raise here. Keep its diagnostic free of raw order data.
            _detach_data_redacted_error_traceback(exc)
            error = exc
        del self, args, kwargs, result, checkpoint
        _raise_data_redacted_error(error)

    return cast(_Snapshot, copy_order)


def _same_installation(first: InstalledPlugin, second: InstalledPlugin) -> bool:
    return first.plugin is second.plugin and first.policy_id == second.policy_id


# Inspect class definitions without using a publisher's logging or redaction
# view of them. An empty class default doesn't prove the instance is empty.
_type_namespace = vars(type)["__dict__"].__get__
_type_bases = vars(type)["__mro__"].__get__


def _class_definition(cls: type[object], name: str) -> object:
    for base in _type_bases(cls):
        if name in (fields := _type_namespace(base)):
            return cast(object, fields[name])
    return None


def _stored_field(owner: object, name: str, absent: object = None) -> object:
    # Prove absence without asking a catalog. Let Python read the real field,
    # including inherited slots and instances whose __dict__ is a redacted view.
    cls = type(owner)
    if _class_definition(cls, "__getattribute__") is object.__getattribute__:
        field = _class_definition(cls, name)
        kind = type(field)
        if field is None or kind is tuple or kind is list or kind is MemberDescriptorType:
            try:
                return cast(object, object.__getattribute__(owner, name))
            except AttributeError:
                if _class_definition(cls, "__getattr__") is None:
                    return absent
            except TypeError:  # An unrelated type's slot.
                return None
    return None


def declared_plugin_entries(owner: object) -> Sequence[PluginEntry[Any]] | None:
    """Return the actual plain declaration, or None when preflight can't verify it."""
    entries = _stored_field(owner, "plugins")
    if type(entries) is tuple or type(entries) is list:
        return cast("Sequence[PluginEntry[Any]]", entries)
    return None


def _declares_no_plugins(owner: object) -> bool:
    entries = declared_plugin_entries(owner)
    return entries is not None and not entries


def _ordinary_agent(agent: Agent[Any] | None) -> bool:
    from .._public_agent import _PUBLIC_AGENT_ATTR
    from ..agent import Agent

    if agent is None:
        return True
    public = _stored_field(agent, _PUBLIC_AGENT_ATTR, agent)
    return (public is agent or issubclass(type(public), Agent)) and _declares_no_plugins(public)


def refuse_unchecked_snapshot() -> NoReturn:
    raise PluginError(
        "Runner hasn't verified that this stream can save all the required plugin checks. "
        "Finish reading the stream before saving it. If you still can't save the result, "
        "keep the latest verified checkpoint and check which actions already took effect."
    )


def needs_plugin_checkpoint(state: RunState[Any]) -> bool:
    """Include confirmed reviews whose response hasn't been saved yet."""
    return state._has_plugin_checks(recorded_only=True) or state._review_checkpoint is None


def is_native_submission(
    config: RunConfig,
    root: Agent[Any],
    state: RunState[Any] | None,
    parent: InheritedPlugins | None,
) -> bool:
    # Preserve early native checkpoints, including cancellation diagnostics.
    # Until its worker starts we can't verify even a known policy.
    if parent is not None and (parent.shared or parent.required):
        return False
    if not _declares_no_plugins(config) or not _ordinary_agent(root):
        return False
    if state is None:
        return True
    if state._current_agent is not root and not _ordinary_agent(state._current_agent):
        return False

    # A nested Agent may already owe a review even if the starting Agent has no plugins.
    for checkpoint in state._checkpoint_tree():
        if needs_plugin_checkpoint(checkpoint):
            return False
        original = checkpoint._starting_agent
        if checkpoint._bound_plugin_checks is None and original is not root:
            if not _ordinary_agent(original):
                return False
    return True


class RunRequirements:
    """Resolve saved requirements against live installations. Keep callbacks out of state."""

    def __init__(
        self,
        bind: Callable[[Agent[Any]], tuple[InstalledPlugin, ...]],
        shared: tuple[InstalledPlugin, ...],
        root: Agent[Any],
        state: RunState[Any] | None,
        parent: tuple[InstalledPlugin, ...],
    ) -> None:
        self._entries: dict[str, InstalledPlugin] = {}
        self._run_entry_count = len(shared)
        self.records: tuple[RequiredCheck, ...] = ()
        self._agents: dict[str, Agent[Any]] | None = None
        self._root = root
        self._state: RunState[Any] | None = None
        self._resuming_response = True
        self._add(parent, owner=None)
        self._add(shared, owner=None)
        self.visit(root, bind(root))
        if state is not None:
            self._restore(state, bind, state._bound_plugin_checks or ())

    def _restore(
        self,
        state: RunState[Any],
        bind: Callable[[Agent[Any]], tuple[InstalledPlugin, ...]],
        owed: Iterable[RequiredCheck],
    ) -> None:
        # Recover earlier owners before accepting new delegate-local requirements.
        for saved in owed:
            if not self.covers(saved) and saved.owner is not None:
                owner = saved.owner.resolve(self._root, self._graph())
                if owner is not None:
                    self._add(
                        tuple(e for e in bind(owner) if e.policy_id == saved.required),
                        owner,
                    )
            if not self.covers(saved):
                raise plugin_failure(
                    f"Restore RequiredChecks for {saved.publisher!r} with "
                    f"policy_id={saved.required!r} and the {saved.hook} hook to resume. "
                    "If Runner cannot verify where this check is installed, move its binding "
                    "to the approved starting Agent or RunConfig. Then retry the same order."
                )
        current = state._current_agent
        if current is not None:
            self.visit(current, bind(current))
        if self._entries or any(state._reviewed_invocations()):
            self.validate_graph(state)

    def validate_graph(self, state: RunState[Any]) -> None:
        current = state._current_agent
        if state._starting_agent is not self._root or (
            current is not None
            and current is not self._root
            and not any(agent is current for agent in self._graph().values())
        ):
            raise plugin_failure(
                "The protected order is bound to a different Agent graph. "
                "Restore the snapshot with RunState.from_string using today's approved Agent."
            )

    def _graph(self) -> dict[str, Agent[Any]]:
        if self._agents is None:
            from .._run_state_agent_identity import _build_agent_identity_map

            self._agents = _build_agent_identity_map(self._root)
        return self._agents

    def covers(self, saved: RequiredCheck) -> bool:
        live = self._entries.get(saved.required)
        return (
            live is not None
            and live.plugin.name == saved.publisher
            and getattr(live.plugin, saved.hook) is not None
        )

    @classmethod
    def outstanding(
        cls,
        source: Agent[Any],
        config: RunConfig | None,
        state: RunState[Any],
        checks: frozenset[RequiredCheck],
    ) -> frozenset[RequiredCheck]:
        """Which obligations still need a deeper installation in this branch?"""
        from .._public_agent import get_public_agent
        from .plugins import resolve_plugins

        shared = resolve_plugins(config, "RunConfig.plugins", declared_only=True)

        def bind(agent: Agent[Any]) -> tuple[InstalledPlugin, ...]:
            return resolve_plugins(
                get_public_agent(agent), "Agent.plugins", inherited=shared, declared_only=True
            )

        live = cls(bind, shared, source, None, ())
        live.validate_graph(state)
        live._restore(state, bind, (c for c in state._required_plugin_checks if c in checks))
        return frozenset(c for c in checks if not live.covers(c))

    def _add(self, entries: tuple[InstalledPlugin, ...], owner: Agent[Any] | None) -> None:
        for entry in entries:
            required = entry.policy_id
            if required is None:
                continue
            previous = self._entries.get(required)
            if previous is not None:
                if _same_installation(previous, entry):
                    continue
                raise plugin_failure(
                    f"{previous.label} and {entry.label} claim policy_id={required!r}. "
                    "Give independent checks distinct requirement IDs.",
                    PluginConflictError,
                )
            ref = (
                HandoffAgentRef.capture(self._root, self._graph(), owner)
                if owner is not None and owner is not self._root
                else None
            )
            self._entries[required] = entry
            self.records += tuple(
                RequiredCheck(required=required, publisher=entry.plugin.name, hook=hook, owner=ref)
                for hook in _CHECK_HOOKS
                if getattr(entry.plugin, hook) is not None
            )

    def snapshot(self) -> tuple[InstalledPlugin, ...]:
        return tuple(self._entries.values())

    def begin_model_turn(self) -> None:
        self._resuming_response = False

    def require_reviewed_result(self, until_bound: ExitStack | None) -> ExitStack | None:
        """Return None when the order or its child needs the next response before filing."""
        if not self._resuming_response:
            until_bound = None
        if self._state is not None:
            pending = self._state._unrecorded_reviews
            if until_bound is None:
                pending.add(None)
            else:
                proposal = object()
                pending.add(proposal)
                self._state._last_review = proposal
                until_bound.callback(pending.remove, proposal)
        return until_bound

    def attach(self, state: RunState[Any]) -> None:
        """Commit the validated requirements to this run's checkpoint."""
        self._state = state
        state._bound_plugin_checks = self.records

    def visit(self, agent: Agent[Any], local: tuple[InstalledPlugin, ...]) -> None:
        self._add(local, owner=agent)
        self.for_hook(local, None)
        if self._state is not None:
            self._state._bound_plugin_checks = self.records

    def for_hook(
        self, local: tuple[InstalledPlugin, ...], hook: str | None
    ) -> tuple[InstalledPlugin, ...]:
        if not self._entries:
            return local
        by_name = {e.plugin.name: e for e in local}
        inherited = []
        for entry in self._entries.values():
            other = by_name.get(entry.plugin.name)
            if other is not None:
                if not _same_installation(entry, other):
                    raise plugin_failure(
                        f"{entry.label} and {other.label} have the same plugin name. "
                        "Remove the duplicate installation on the delegate.",
                        PluginConflictError,
                    )
            elif (
                hook is not None
                and hook in _CHECK_HOOKS
                and getattr(entry.plugin, hook) is not None
            ):
                inherited.append(entry)
            by_name[entry.plugin.name] = entry
        if not inherited:
            return local
        run_entries = local[: self._run_entry_count]
        agent_entries = local[self._run_entry_count :]
        return (*run_entries, *inherited, *agent_entries)
