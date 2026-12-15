"""Private bindings for bundled model behavior. No per-run state lives here."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import _persistent_reasoning

if TYPE_CHECKING:
    import asyncio

    from ..items import RunItem, TResponseInputItem
    from ..model_settings import ModelSettings
    from ..tool import Tool


@dataclass(frozen=True)
class _ModelPlugin:
    enabled: Callable[[ModelSettings | None, ModelSettings | None], bool | None]
    default_max_turns: int | None
    has_tool_conflict: Callable[[list[Tool], Sequence[str]], bool]
    prepare_tools: Callable[
        [list[Tool], ModelSettings, asyncio.Event | None, Sequence[str]], list[Tool]
    ]
    continuation_input: Callable[
        [
            str | Sequence[TResponseInputItem],
            Sequence[RunItem],
            Sequence[TResponseInputItem],
            str | None,
        ],
        TResponseInputItem | None,
    ]

    # History may outlive the setting that produced it, including across a handoff.
    is_replay_input: Callable[[object], bool]
    is_replay_output: Callable[[object], bool]
    restore_output: Callable[[Mapping[str, Any]], dict[str, Any]]


bundled_plugin = _ModelPlugin(
    enabled=_persistent_reasoning.enabled,
    default_max_turns=None,
    has_tool_conflict=_persistent_reasoning.has_tool_conflict,
    prepare_tools=_persistent_reasoning.tools_for_run,
    continuation_input=_persistent_reasoning.renewal_input,
    is_replay_input=_persistent_reasoning.is_timing_input,
    is_replay_output=_persistent_reasoning.is_timing_output,
    restore_output=_persistent_reasoning.restore_timing_output,
)


def run_plugin_for(settings: ModelSettings, override: ModelSettings | None) -> _ModelPlugin | None:
    """Select execution behavior before model resolution and pending-input admission."""
    return bundled_plugin if bundled_plugin.enabled(settings, override) else None
