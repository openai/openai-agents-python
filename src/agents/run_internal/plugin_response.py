"""Release a captured model response only after editing and checking it as a whole."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from openai.types.responses import ResponseOutputItem

from .._response_parts import replace_parts, response_parts
from ..exceptions import PluginError, _raise_data_redacted_error
from ..memory import Session, is_openai_responses_compaction_aware_session
from ..memory.openai_conversations_session import OpenAIConversationsSession
from ..models.openai_responses import OpenAIResponsesModel
from ..plugins import PluginContext
from .plugin_scope import plugin_failure
from .plugins import (
    InstalledPlugin,
    active_plugins,
    check_plugin_dispatch,
    invoke_hook,
    report_event,
)
from .reply_capture import ReplyCapture

if TYPE_CHECKING:
    from ..agent import Agent
    from ..models.interface import Model
    from ..run_context import RunContextWrapper
    from .model_request import ModelRequest

_Hook = tuple[InstalledPlugin, PluginContext[Any]]


@dataclass(repr=False)
class ProtectedReply:
    capture: ReplyCapture
    editors: tuple[_Hook, ...]
    checkers: tuple[_Hook, ...]

    async def _edit_and_check(self) -> list[ResponseOutputItem]:
        output = self.capture.output
        # No task or retry callback should retain the candidate through this object.
        self.capture.output = None
        if output is None:
            raise plugin_failure("There is no completed reply to release.")
        parts = response_parts(output)
        for entry, ctx in self.editors:
            editor = entry.plugin.filter_response
            assert editor is not None
            values = await invoke_hook(entry, ctx, "filter_response", editor, parts)
            if values is None:
                continue
            try:
                replace_parts(output, values)
            except ValueError as exc:
                # replace_parts raises only SDK-authored explanations.
                reason = str(exc)
            else:
                parts = response_parts(output)
                report_event(entry, ctx, "filter_response", "edited")
                continue
            report_event(entry, ctx, "filter_response", "failed")
            raise plugin_failure(f"{entry.label} failed in filter_response. {reason}")

        failure: PluginError | None = None
        for entry, ctx in self.checkers:
            check = entry.plugin.check_response
            assert check is not None
            try:
                await invoke_hook(entry, ctx, "check_response", check, parts)
            except PluginError as exc:
                failure = failure or exc
            else:
                report_event(entry, ctx, "check_response", "checked")
        check_plugin_dispatch()
        if failure is not None:
            raise failure
        return output

    async def release(self) -> list[ResponseOutputItem]:
        """Keep hook arguments out of error tracebacks, including on cancellation."""
        try:
            return await self._edit_and_check()
        except BaseException as exc:
            failure = BaseException.with_traceback(exc, None)
        _raise_data_redacted_error(failure)

    def close(self) -> None:
        self.capture.output = None


def protect_reply(
    agent: Agent[Any],
    wrapper: RunContextWrapper[Any],
    model: Model,
    request: ModelRequest,
    *,
    tracing_disabled: bool,
    server_managed: bool,
    session: Session | None,
) -> ProtectedReply | None:
    """Bind protection to the resolved model and settings for this one logical request."""
    editors = tuple(
        (entry, ctx)
        for entry, ctx in active_plugins(agent, wrapper)
        if entry.plugin.filter_response is not None
    )
    checkers = tuple(
        (entry, ctx)
        for entry, ctx in active_plugins(agent, wrapper, hook="check_response")
        if entry.plugin.check_response is not None
    )
    if not editors and not checkers:
        return None
    if type(model) is not OpenAIResponsesModel:
        from ..testing.model import ScriptedModel

        if type(model) is not ScriptedModel:
            raise plugin_failure(
                f"Protected replies do not support {type(model).__name__}. "
                "Select OpenAIResponsesModel (HTTP) or ScriptedModel."
            )
    if request["model_settings"].preserve_raw_usage is True:
        raise plugin_failure("Set preserve_raw_usage=False to protect replies.")
    if (
        server_managed
        or isinstance(session, OpenAIConversationsSession)
        or is_openai_responses_compaction_aware_session(session)
    ):
        raise plugin_failure(
            "Protected replies require local replay. Use a local session or to_input_list() "
            "and disable server-managed continuation and compaction."
        )
    capture = ReplyCapture(model, request, tracing_disabled=tracing_disabled)
    return ProtectedReply(capture, editors, checkers)
