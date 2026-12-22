"""Prove required checks are installed before a paused call's siblings can start."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .._plugin_state import RequiredCheck
from .._tool_identity import (
    FunctionToolLookupKey,
    build_function_tool_lookup_map,
    get_function_tool_lookup_key_for_call,
    get_function_tool_lookup_keys,
)
from .._tool_invocation import tool_invocation_identity_and_scope
from ..agent import _declared_router_tools
from ..tool import FunctionTool, Tool, _declared_delegate_config
from .plugin_checks import RunRequirements
from .plugin_scope import plugin_failure
from .plugins import current_plugin_run

if TYPE_CHECKING:
    from ..agent import Agent
    from ..run_state import RunState


@dataclass(frozen=True)
class PausedDelegate:
    tool: FunctionToolLookupKey
    state: RunState[Any]
    children: tuple[PausedDelegate, ...]
    checks: frozenset[RequiredCheck]


def reserve_paused_delegates(state: RunState[Any]) -> tuple[PausedDelegate, ...]:
    """Require a live dispatch for each tool resuming protected work."""
    selected = []
    for call, child in state._child_checkpoint_calls(active_only=True):
        children = reserve_paused_delegates(child)
        if children or child._has_plugin_checks():
            key = get_function_tool_lookup_key_for_call(call.tool_call)
            if key is None:
                raise plugin_failure(
                    "The paused delegation has no tool name. Restore the saved order."
                )
            # The review may be inside a child whose optional plugin is now gone.
            identity = tool_invocation_identity_and_scope(call.tool_call, tool_lookup_key=key)
            if (
                state._context is None
                or (issued := state._context._recorded_invocation(identity)) is None
            ):
                raise plugin_failure(
                    "Cannot verify which tool call was paused. "
                    "Restore the RunState saved by the worker that paused for review."
                )
            issued.tool_check_reserved = True
            checks = frozenset(child._required_plugin_checks).union(*(d.checks for d in children))
            selected.append(PausedDelegate(key, child, children, checks))
    return tuple(selected)


def _verify(
    branch: PausedDelegate,
    owed: frozenset[RequiredCheck],
    parent: Agent[Any] | None,
    selected: Mapping[FunctionToolLookupKey, FunctionTool] | None = None,
) -> None:
    if not owed:
        return

    candidates: Sequence[FunctionTool]
    if selected is not None:
        actual = selected.get(branch.tool)
        candidates, complete = (actual,) if actual is not None else (), True
    else:
        tools, complete = _declared_router_tools(parent)
        candidates = tuple(
            t
            for t in tools
            if isinstance(t, FunctionTool)
            and t.is_enabled is not False
            and branch.tool in get_function_tool_lookup_keys(t)
        )

    # Protected resumes require this exact Agent. Establish that it is part of
    # today's approved branch before using it as a source of checks.
    source = branch.state._starting_agent
    if source is None or not any(t._agent_instance is source for t in candidates):
        check = min(owed, key=lambda c: (c.required, c.publisher, c.hook))
        raise plugin_failure(
            f"Cannot verify {check.publisher!r} ({check.hook}, policy_id={check.required!r}) "
            f"on the paused {branch.tool[-1]!r} route. Check that today's delegation tool "
            "is enabled and reaches the approved Agent. For a private router, move the "
            "RequiredChecks binding to the starting Agent or RunConfig. Retry the same order."
        )

    # An opaque supplier can still reach this Agent with unknown settings. A
    # config check counts only when it is guaranteed by every possible invoker.
    configs = (
        tuple(_declared_delegate_config(t, source) for t in candidates) if complete else (None,)
    )
    remaining = frozenset(
        check
        for config in configs
        for check in RunRequirements.outstanding(source, config, branch.state, owed)
    )
    for child in branch.children:
        _verify(child, remaining & child.checks, branch.state._current_agent)


def validate_paused_delegates(
    state: RunState[Any], tools: Sequence[Tool], delegates: tuple[PausedDelegate, ...]
) -> None:
    run = current_plugin_run()
    if run is None:
        raise plugin_failure("Use Runner to resume an order with required plugin checks.")
    run.required.validate_graph(state)
    actual = build_function_tool_lookup_map([t for t in tools if isinstance(t, FunctionTool)])
    for branch in delegates:
        owed = frozenset(c for c in branch.checks if not run.required.covers(c))
        _verify(branch, owed, state._current_agent, actual)
