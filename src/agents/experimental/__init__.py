"""Opt-in agent APIs that may change as their contracts evolve."""

from __future__ import annotations

from collections.abc import Sequence

from typing_extensions import TypedDict

from ..components.internal.contributions import AgentComponent as _AgentComponent

__all__ = ["ExperimentalAgentConfig"]


# TODO: Keep composition experimental while replacement and conflict rules are still evolving.
# Validate composition, replacement, conflicts, lifecycle and resume across multiple real uses
# and review the public API before graduating this setting.
class ExperimentalAgentConfig(TypedDict, total=False):
    """Opt-in agent settings whose contracts may change."""

    components: Sequence[_AgentComponent]
