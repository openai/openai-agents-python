from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Generic

from ..agent import Agent
from ..items import InputItem
from ..model_settings import ModelSettings
from ..models._plugins import _ModelPlugin
from ..models.interface import Model, ModelProvider
from ..run_context import TContext

__all__ = [
    "AgentBindings",
    "bind_execution_agent",
    "bind_public_agent",
]


@dataclass(frozen=True)
class _PreparedAdapter:
    """An unused provider selection, valid only for the same agent, provider and name."""

    agent: Agent[Any]
    provider: ModelProvider
    name: str | None
    model: Model
    defaults: ModelSettings


@dataclass
class _TurnModel:
    """Keep the prepared adapter separate from the actual request's plugin."""

    adapter: _PreparedAdapter | None = None
    plugin: _ModelPlugin | None = None
    continuation: InputItem | None = None
    continuation_omitted: bool = False
    steer: asyncio.Future[None] | None = None
    dispatched: bool = False


@dataclass(frozen=True)
class AgentBindings(Generic[TContext]):
    """Carry the public and execution agent identities for a turn."""

    public_agent: Agent[TContext]
    execution_agent: Agent[TContext]
    model_settings_overrides: ModelSettings | None = None
    turn_model: _TurnModel = field(default_factory=_TurnModel, repr=False, compare=False)

    @property
    def base_settings(self) -> ModelSettings:
        """Use the public agent to distinguish implicit defaults from execution-only clones."""
        if (
            self.turn_model.adapter is not None
            and self.public_agent._uses_implicit_model_settings()
        ):
            return self.turn_model.adapter.defaults
        return self.public_agent.model_settings


def bind_public_agent(agent: Agent[TContext]) -> AgentBindings[TContext]:
    """Build bindings for non-rewritten execution where both identities are the same."""
    return AgentBindings(public_agent=agent, execution_agent=agent)


def bind_execution_agent(
    *,
    public_agent: Agent[TContext],
    execution_agent: Agent[TContext],
    model_settings_overrides: ModelSettings | None = None,
) -> AgentBindings[TContext]:
    """Build bindings for execution-only clones such as sandbox-prepared agents."""
    return AgentBindings(
        public_agent=public_agent,
        execution_agent=execution_agent,
        model_settings_overrides=model_settings_overrides,
    )
