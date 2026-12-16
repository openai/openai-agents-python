from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Generic

from ..agent import Agent
from ..model_settings import ModelSettings
from ..run_context import TContext

if TYPE_CHECKING:
    from ..run_state import RunState, _MemoryCheckpointBindings

__all__ = [
    "AgentBindings",
    "bind_execution_agent",
    "bind_public_agent",
]


@dataclass
class _MemoryTurn(Generic[TContext]):
    """Retain only the grants checked for this turn, by key and handler."""

    bindings: _MemoryCheckpointBindings
    state: RunState[TContext] | None
    approved: dict[str, dict[int, object]] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentBindings(Generic[TContext]):
    """Carry the public and execution agent identities for a turn."""

    public_agent: Agent[TContext]
    execution_agent: Agent[TContext]
    model_settings_overrides: ModelSettings | None = None
    memory_turn: _MemoryTurn[TContext] | None = None


def bind_public_agent(
    agent: Agent[TContext],
    *,
    memory_turn: _MemoryTurn[TContext] | None = None,
) -> AgentBindings[TContext]:
    """Build bindings for non-rewritten execution where both identities are the same."""
    return AgentBindings(public_agent=agent, execution_agent=agent, memory_turn=memory_turn)


def bind_execution_agent(
    *,
    public_agent: Agent[TContext],
    execution_agent: Agent[TContext],
    model_settings_overrides: ModelSettings | None = None,
    memory_turn: _MemoryTurn[TContext] | None = None,
) -> AgentBindings[TContext]:
    """Build bindings for execution-only clones such as sandbox-prepared agents."""
    return AgentBindings(
        public_agent=public_agent,
        execution_agent=execution_agent,
        model_settings_overrides=model_settings_overrides,
        memory_turn=memory_turn,
    )
