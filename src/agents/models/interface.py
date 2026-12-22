from __future__ import annotations

import abc
import enum
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Literal, TypeVar, cast

from openai.types.responses import ResponseCompletedEvent, ResponseIncompleteEvent
from openai.types.responses.response_prompt_param import ResponsePromptParam

from ..agent_output import AgentOutputSchemaBase
from ..handoffs import Handoff
from ..items import ModelResponse, TResponseInputItem, TResponseStreamEvent, _StreamResponseControl
from ..tool import Tool

if TYPE_CHECKING:
    from ..model_settings import ModelSettings
    from ..retry import ModelRetryAdvice, ModelRetryAdviceRequest

_TerminalEvent = TypeVar("_TerminalEvent", bound=ResponseCompletedEvent | ResponseIncompleteEvent)


class ModelTracing(enum.Enum):
    DISABLED = 0
    """Tracing is disabled entirely."""

    ENABLED = 1
    """Tracing is enabled, and all data is included."""

    ENABLED_WITHOUT_DATA = 2
    """Tracing is enabled, but inputs/outputs are not included."""

    def is_disabled(self) -> bool:
        return self == ModelTracing.DISABLED

    def include_data(self) -> bool:
        return self == ModelTracing.ENABLED


class Model(abc.ABC):
    """The base interface for calling an LLM.

    Model implementations must assign a non-empty call ID to each tool invocation. A call ID must
    identify one canonical invocation for the lifetime of the run and its serialized resume
    lineage; it must not be reused for changed tool identity or payload. An exact completed replay
    may be omitted by the runtime without re-executing the invocation. Tool outputs must retain the
    call ID for correlation.
    """

    def get_default_model_settings(self) -> ModelSettings | None:
        """Return defaults for this model, or None to retain the agent's implicit defaults.

        The default implementation recognizes adapters exposing a string ``model`` name.
        Adapters with namespaced identifiers can override this using their canonical model name.
        Explicit agent settings and explicit model selections take precedence over this hook.
        """
        from .default_models import get_default_model_settings

        name = getattr(self, "model", None)
        return get_default_model_settings(name) if isinstance(name, str) else None

    def _reports_dispatch(self, *, stream: bool) -> bool:
        """Whether this request path can charge the turn when it sends."""
        return False

    def _get_request_settings(
        self,
        settings: ModelSettings,
        *,
        prompt: ResponsePromptParam | None,
        has_tools: bool,
        implicit_fields: set[str],
    ) -> ModelSettings:
        """Adjust the inferred fields after the runner resolves explicit overrides."""
        return settings

    def get_live_input_mode(self) -> Literal["steer", "queue", "defer"]:
        """Tell the runner how this model can accept live input.

        Return ``"steer"`` (the default) if the runner can cancel an open request
        and safely start another. The runner also checks the request's tools and
        conversation settings before interrupting.

        Return ``"queue"`` if cancelling the local request could leave remote work
        running. The runner lets the request finish and delivers the correction
        as a follow-up. Return ``"defer"`` while a protocol requires other input
        first, such as outstanding tool results. The runner checks again before
        taking messages from the queue.
        """
        return "steer"

    async def _cleanup_on_run_end(self, owner: object) -> None:
        """Release run-scoped resources after the runner finishes using this model."""
        return None

    async def close(self) -> None:
        """Release any resources held by the model.

        Models that maintain persistent connections can override this. The default implementation
        is a no-op.
        """
        return None

    def get_retry_advice(self, request: ModelRetryAdviceRequest) -> ModelRetryAdvice | None:
        """Return provider-specific retry guidance for a failed model request.

        Models can override this to surface transport- or provider-specific hints such as replay
        safety, retry-after delays, or explicit server retry guidance.
        """
        return None

    @staticmethod
    def with_turn_decision(
        event: _TerminalEvent,
        *,
        end_turn: bool | None = None,
        checkpoint_reason: str | None = None,
    ) -> _TerminalEvent:
        """Return a shallow copy of a completed or incomplete event with the adapter's decision.

        In ``stream_response``, yield the copy to supply the same decision as on ``ModelResponse``.
        Set ``end_turn=False`` to continue after a progress message, or pass a ``checkpoint_reason``
        to pause for resume. An incomplete event needs a checkpoint reason to avoid an error.

        Validate the provider response first. The runner does not trust wire fields as decisions,
        and this helper cannot override a rejected event.
        """
        tagged = cast(_TerminalEvent, event.model_copy())
        control = getattr(event, "_agents_control", None)
        if isinstance(control, _StreamResponseControl) and control.rejected:
            return tagged
        object.__setattr__(
            tagged, "_agents_control", _StreamResponseControl(checkpoint_reason, end_turn)
        )
        return tagged

    @abc.abstractmethod
    async def get_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        tracing: ModelTracing,
        *,
        previous_response_id: str | None,
        conversation_id: str | None,
        prompt: ResponsePromptParam | None,
    ) -> ModelResponse:
        """Get a response from the model.

        Args:
            system_instructions: The system instructions to use.
            input: The input items to the model, in OpenAI Responses format.
            model_settings: The model settings to use.
            tools: The tools available to the model.
            output_schema: The output schema to use.
            handoffs: The handoffs available to the model.
            tracing: Tracing configuration.
            previous_response_id: the ID of the previous response. Generally not used by the model,
                except for the OpenAI Responses API.
            conversation_id: The ID of the stored conversation, if any.
            prompt: The prompt config to use for the model.

        Returns:
            The full model response.
        """
        pass

    @abc.abstractmethod
    def stream_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        tracing: ModelTracing,
        *,
        previous_response_id: str | None,
        conversation_id: str | None,
        prompt: ResponsePromptParam | None,
    ) -> AsyncIterator[TResponseStreamEvent]:
        """Stream a response from the model.

        After validating a progress message, use
        ``yield self.with_turn_decision(event, end_turn=False)`` on its terminal event.

        Args:
            system_instructions: The system instructions to use.
            input: The input items to the model, in OpenAI Responses format.
            model_settings: The model settings to use.
            tools: The tools available to the model.
            output_schema: The output schema to use.
            handoffs: The handoffs available to the model.
            tracing: Tracing configuration.
            previous_response_id: the ID of the previous response. Generally not used by the model,
                except for the OpenAI Responses API.
            conversation_id: The ID of the stored conversation, if any.
            prompt: The prompt config to use for the model.

        Returns:
            An iterator of response stream events, in OpenAI Responses format.
        """
        pass


class ModelProvider(abc.ABC):
    """The base interface for a model provider.

    Model provider is responsible for looking up Models by name.
    """

    @abc.abstractmethod
    def get_model(self, model_name: str | None) -> Model:
        """Get a model by name.

        Args:
            model_name: The name of the model to get.

        Returns:
            The model.
        """

    async def aclose(self) -> None:
        """Release any resources held by the provider.

        Providers that cache persistent models or network connections can override this. The
        default implementation is a no-op.
        """
        return None
