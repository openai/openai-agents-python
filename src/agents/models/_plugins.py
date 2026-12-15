"""Private bindings for bundled model behavior. No per-run state lives here."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import _persistent_reasoning

if TYPE_CHECKING:
    import asyncio

    from ..items import RunItem, TResponseInputItem
    from ..memory.session import Session
    from ..model_settings import ModelSettings
    from ..tool import Tool


@dataclass(frozen=True)
class _ModelPlugin:
    enabled: Callable[[ModelSettings | None, ModelSettings | None], bool | None]
    reject_unsupported_settings: Callable[[ModelSettings], None]
    supports_session: Callable[[Session | None, str | None], bool]
    validate_session: Callable[[Session | None, ModelSettings | None, bool, str | None], None]
    default_max_turns: int | None
    has_tool_conflict: Callable[[list[Tool], Sequence[str]], bool]
    prepare_tools: Callable[
        [list[Tool], ModelSettings, Sequence[asyncio.Event], Sequence[str]], list[Tool]
    ]
    local_replay_start: Callable[[ModelSettings, Sequence[RunItem]], int | None]
    can_interrupt_request: Callable[[ModelSettings, Sequence[Tool]], bool]
    continuation_checkpoints: frozenset[str]
    continuation_input: Callable[
        [
            str | Sequence[TResponseInputItem],
            Sequence[RunItem],
            Sequence[TResponseInputItem],
            str | None,
            bool | None,
        ],
        TResponseInputItem | None,
    ]

    # History may outlive the setting that produced it, including across a handoff.
    is_replay_input: Callable[[object], bool]
    is_replay_output: Callable[[object], bool]
    restore_output: Callable[[Mapping[str, Any]], dict[str, Any]]


bundled_plugin = _ModelPlugin(
    enabled=_persistent_reasoning.enabled,
    reject_unsupported_settings=_persistent_reasoning.reject_persistent_reasoning,
    supports_session=_persistent_reasoning.supports_session,
    validate_session=_persistent_reasoning.validate_session,
    default_max_turns=None,
    has_tool_conflict=_persistent_reasoning.has_tool_conflict,
    prepare_tools=_persistent_reasoning.tools_for_run,
    local_replay_start=_persistent_reasoning.local_replay_start,
    can_interrupt_request=_persistent_reasoning.can_interrupt_request,
    continuation_checkpoints=_persistent_reasoning.CONTINUATION_CHECKPOINTS,
    continuation_input=_persistent_reasoning.renewal_input,
    is_replay_input=_persistent_reasoning.is_timing_input,
    is_replay_output=_persistent_reasoning.is_replay_output,
    restore_output=_persistent_reasoning.restore_output,
)


def run_plugin_for(settings: ModelSettings, override: ModelSettings | None) -> _ModelPlugin | None:
    """Select execution behavior before model resolution and pending-input admission."""
    return bundled_plugin if bundled_plugin.enabled(settings, override) else None
