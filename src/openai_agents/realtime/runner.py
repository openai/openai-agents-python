"""Minimal realtime session implementation for voice agents."""

from __future__ import annotations

from typing_extensions import deprecated as _deprecated

from ..classic.run_context import TContext
from .agent import RealtimeAgent
from .config import (
    RealtimeRunConfig,
)
from .model import (
    RealtimeModel,
    RealtimeModelConfig,
)
from .openai_realtime import OpenAIRealtimeWebSocketModel
from .session import RealtimeSession


@_deprecated("Use async with agent.start() as session.", category=None)
class RealtimeRunner:
    """Deprecated. Use `async with agent.start() as session`."""

    def __init__(
        self,
        starting_agent: RealtimeAgent,
        *,
        model: RealtimeModel | None = None,
        config: RealtimeRunConfig | None = None,
    ) -> None:
        """Initialize the realtime runner.

        Args:
            starting_agent: The agent to start the session with.
            model: The model to use. If not provided, will use a default OpenAI realtime model.
            config: Override parameters to use for the entire run.
        """
        self._starting_agent = starting_agent
        self._config = config
        self._model = model if model is not None else OpenAIRealtimeWebSocketModel()

    async def run(
        self, *, context: TContext | None = None, model_config: RealtimeModelConfig | None = None
    ) -> RealtimeSession:
        """Deprecated. Use `async with agent.start() as session`.

        Args:
            context: The context to use for the session.
            model_config: Override parameters to use for this session's model.

        Returns:
            RealtimeSession: A session object that allows bidirectional communication with the
            realtime model.
        """
        return RealtimeSession(
            model=self._model,
            agent=self._starting_agent,
            context=context,
            model_config=model_config,
            run_config=self._config,
        )
