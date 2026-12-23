from __future__ import annotations

import abc
from collections.abc import AsyncIterator

from ..agent import Agent
from ..exceptions import UserError
from ..items import TResponseInputItem
from ..result import RunResultStreaming
from ..run import Runner
from ..run_context import TContext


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
    """Run a single agent and save each completed turn in the input history.

    A model checkpoint raises `UserError`. Subclass `VoiceWorkflowBase` to handle checkpoints.
    """

    def __init__(
        self,
        agent: Agent[TContext],
        callbacks: SingleAgentWorkflowCallbacks | None = None,
        *,
        context: TContext | None = None,
    ):
        """Create a new single agent voice workflow.

        Args:
            agent: The agent to run.
            callbacks: Optional callbacks to call during the workflow.
            context: Optional application context forwarded to every agent run.
        """
        self._input_history: list[TResponseInputItem] = []
        self._current_agent = agent
        self._callbacks = callbacks
        self._context = context

    async def run(self, transcription: str) -> AsyncIterator[str]:
        if self._callbacks is not None:
            self._callbacks.on_run(self, transcription)

        result = Runner.run_streamed(
            self._current_agent,
            [*self._input_history, {"role": "user", "content": transcription}],
            context=self._context,
        )

        async for chunk in VoiceWorkflowHelper.stream_text_from(result):
            yield chunk

        if result.checkpoint_reason is not None:
            raise UserError(
                "SingleAgentVoiceWorkflow cannot resume a model checkpoint. "
                "Use a custom voice workflow to save result.to_state() and resume the run."
            )

        self._input_history = result.to_input_list()
        self._current_agent = result.last_agent
