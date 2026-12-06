from __future__ import annotations

import abc
import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from importlib.util import find_spec
from types import EllipsisType
from typing import TYPE_CHECKING, Any, cast

from ..agent import Agent
from ..exceptions import (
    _detach_data_redacted_error_traceback,
    _mark_error_data_redacted,
    _raise_data_redacted_error,
)
from ..items import TResponseInputItem
from ..result import RunResultStreaming
from ..run import Runner
from ..run_context import TContext
from ..util._asyncio_tasks import gather_with_cancel

# The standalone Classic distribution does not ship the alpha namespace.
if TYPE_CHECKING or find_spec("openai_agents") is not None:
    from openai_agents.codex.agent import Agent as AlphaAgent
    from openai_agents.codex.environment import Environment
    from openai_agents.codex.provider import ModelProvider
    from openai_agents.codex.result import ConversationState
else:
    AlphaAgent = Environment = ModelProvider = Any


class VoiceWorkflowBase(abc.ABC):
    """
    A base class for a voice workflow. You must implement the `run` method. A "workflow" is any
    code you want, that receives a transcription and yields text that will be turned into speech
    by a text-to-speech model.
    In most cases, you'll create `Agent`s and use `Runner.run_streamed()` to run them, returning
    some or all of the text events from the stream. You can use the `VoiceWorkflowHelper` class to
    help with extracting text events from the stream.
    If you have a simple workflow that has a single starting agent and no custom logic, you can
    use `SingleAgentVoiceWorkflow` directly.
    """

    @abc.abstractmethod
    def run(self, transcription: str) -> AsyncIterator[str]:
        """
        Run the voice workflow. You will receive an input transcription, and must yield text that
        will be spoken to the user. You can run whatever logic you want here. In most cases, the
        final logic will involve calling `Runner.run_streamed()` and yielding any text events from
        the stream.
        """
        pass

    async def on_start(self) -> AsyncIterator[str]:
        """
        Optional method that runs before any user input is received. Can be used
        to deliver a greeting or instruction via TTS. Defaults to doing nothing.
        """
        return
        yield


class VoiceWorkflowHelper:
    @classmethod
    async def stream_text_from(cls, result: RunResultStreaming) -> AsyncIterator[str]:
        """Wraps a `RunResultStreaming` object and yields text events from the stream."""
        async for event in result.stream_events():
            if (
                event.type == "raw_response_event"
                and event.data.type == "response.output_text.delta"
            ):
                yield event.data.delta


class SingleAgentWorkflowCallbacks:
    def on_run(self, workflow: SingleAgentVoiceWorkflow, transcription: str) -> None:
        """Called when the workflow is run."""
        pass


class SingleAgentVoiceWorkflow(VoiceWorkflowBase):
    """A simple voice workflow that runs a single agent. Each transcription and result is added to
    the input history.
    For more complex workflows (e.g. multiple Runner calls, custom message history, custom logic,
    custom configs), subclass `VoiceWorkflowBase` and implement your own logic.

    Alpha agents require `check` and yield settled text only after acceptance. Audio synthesis
    still streams through the pipeline. Only accepted, current alpha turns update history.
    """

    def __init__(
        self,
        agent: Agent[TContext] | AlphaAgent,
        callbacks: SingleAgentWorkflowCallbacks | None = None,
        *,
        context: TContext | None = None,
        check: Callable[[str], Awaitable[bool]] | None = None,
        environment: Environment | EllipsisType = ...,
        provider: ModelProvider | None = None,
    ):
        """Create a new single agent voice workflow.

        Args:
            agent: The agent to run.
            callbacks: Optional callbacks to call during the workflow.
            context: Optional application context forwarded to every Classic agent run.
            check: Required for alpha agents. Accept settled text before synthesis.
            environment: Alpha execution environment, using the Agent default when omitted.
            provider: Optional alpha model provider. Voice model providers are unchanged.
        """
        if not isinstance(agent, Agent):
            if check is None:
                raise ValueError("Alpha voice workflows require an output check")
            if context is not None:
                raise ValueError("Alpha agents do not accept Classic application context")
        elif check is not None or environment is not ... or provider is not None:
            raise ValueError("check, environment and provider require an alpha agent")
        self._input_history: list[TResponseInputItem] = []
        self._current_agent = agent
        self._callbacks = callbacks
        self._context = context
        self._check = check
        self._environment = environment
        self._provider = provider
        self._state: ConversationState | None = None
        self._alpha_generation = 0

    async def run(self, transcription: str) -> AsyncIterator[str]:
        if self._callbacks is not None:
            self._callbacks.on_run(self, transcription)

        if not isinstance(self._current_agent, Agent):
            async for chunk in self._run_alpha(transcription):
                yield chunk
            return

        # Add the transcription to the input history
        self._input_history.append(
            {
                "role": "user",
                "content": transcription,
            }
        )

        # Run the agent
        result = Runner.run_streamed(
            self._current_agent,
            self._input_history,
            context=self._context,
        )

        # Stream the text from the result
        async for chunk in VoiceWorkflowHelper.stream_text_from(result):
            yield chunk

        # Update the input history and current agent
        self._input_history = result.to_input_list()
        self._current_agent = result.last_agent

    async def _run_alpha(self, transcription: str) -> AsyncIterator[str]:
        from openai_agents.codex.extensions.output import OutputRejected, accept_output

        assert not isinstance(self._current_agent, Agent)
        assert self._check is not None
        self._alpha_generation += 1
        generation = self._alpha_generation

        async def check(text: str) -> bool:
            assert self._check is not None
            try:
                # A check may catch cancellation and return True late. Parent cancellation
                # must still win, and its child must settle before the workflow exits.
                return (await gather_with_cancel(self._check(text)))[0]
            except Exception:
                raise OutputRejected("Voice output check failed") from None

        source = self._current_agent.stream(
            transcription,
            environment=self._environment,
            provider=self._provider,
            state=self._state,
        )
        rejection = None
        accepted = None
        try:
            accepted = await accept_output(source, check=check)
            state = (await source.get_final_result()).state
            # A newer turn remains the owner even after it has completed.
            if generation != self._alpha_generation:
                return
            self._state = state
        except (OutputRejected, asyncio.CancelledError) as error:
            _mark_error_data_redacted(error)
            _detach_data_redacted_error_traceback(error)
            rejection = error
        finally:
            source = cast(Any, None)
        if rejection is not None:
            # Do not retain the candidate, credentials or workflow in a public rejection.
            self = cast(Any, None)
            transcription = cast(Any, None)
            check = cast(Any, None)
            _raise_data_redacted_error(rejection)
        assert accepted is not None
        yield accepted.text
