"""Run fresh SDK turns without retaining the SDK's conversation state."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack, closing
from copy import deepcopy
from dataclasses import replace
from typing import Any, Literal, TypeVar

from openai.types.chat import ChatCompletion, ChatCompletionChunk
from openai.types.responses import Response, ResponseFunctionToolCall
from openai.types.responses.response_output_item import McpApprovalRequest
from openai.types.responses.response_usage import ResponseUsage
from pydantic import BaseModel, TypeAdapter
from pydantic_core import from_json
from typing_extensions import TypedDict

from ..._tool_identity import get_function_tool_lookup_key_for_tool
from ...agent import Agent
from ...agent_output import AgentOutputSchemaBase
from ...exceptions import ModelBehaviorError
from ...items import ItemHelpers, ModelResponse, TResponseInputItem
from ...lifecycle import RunHooks
from ...memory import SQLiteSession
from ...model_settings import ModelSettings
from ...models.chatcmpl_helpers import ChatCmplHelpers
from ...models.interface import Model
from ...result import RunResult, RunResultBase
from ...run import Runner
from ...run_config import CallModelData, ModelInputData, RunConfig
from ...run_internal.model_provider_lifecycle import (
    _close_runner_owned_model_provider,
    _normalize_run_config_for_runner,
)
from ...run_internal.turn_preparation import (
    _CheckedInputFilter,
    _CheckedModelInput,
    _has_opaque_history,
)
from ...run_internal.turn_resolution import _collect_program_parent_state
from ...sandbox import SandboxAgent
from ...tool import FunctionTool, Tool
from ...usage import Usage, _response_usage_to_usage, _usage_delta
from .types import TurnRejected

T = TypeVar("T", bound=BaseModel)
_Output = TypeVar("_Output")


class _ThinkingBlock(TypedDict, total=False):
    thinking: str
    signature: str


class _ChatCall(TypedDict, total=False):
    type: Literal["function"] | None
    extra_content: dict[str, Any] | None


class _ChatMessage(TypedDict, total=False):
    """Provider fields consumed or discarded by the Chat converter."""

    reasoning_content: str | None
    thinking_blocks: list[_ThinkingBlock] | None
    tool_calls: list[_ChatCall] | None
    function_call: None
    audio: None


_CHAT_MESSAGE = TypeAdapter(_ChatMessage)


def _fill_usage_defaults(usage: dict[str, Any]) -> None:
    # Aggregate request accounting belongs to SDK adapters. Their private
    # attributes never appear in the serialized provider usage.
    if "_agents_sdk_request_usages" in usage or "_agents_sdk_request_count" in usage:
        raise TurnRejected("The provider returned reserved usage fields.")
    # Accept the same null counts as the SDK. Rebuilding usage would discard
    # nested details that preserve_raw_usage can serialize later.
    for key in (
        "input_tokens",
        "output_tokens",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
    ):
        if key in usage and usage[key] is None:
            usage[key] = 0
    for field, defaults in (
        ("input_tokens_details", {"cached_tokens": 0, "cache_write_tokens": 0}),
        ("output_tokens_details", {"reasoning_tokens": 0}),
    ):
        if field not in usage:
            continue
        details = usage[field]
        if details is None:
            usage[field] = defaults
        elif isinstance(details, dict):
            for key in defaults:
                if details.get(key) is None:
                    details[key] = 0


def _terminal_rejection(response: object) -> TurnRejected:
    error = TurnRejected("The model returned an incomplete response.")
    if isinstance(response, ModelBehaviorError):
        usage = response._terminal_usage
    elif isinstance(response, Response) and isinstance(response.usage, ResponseUsage):
        data = response.usage.model_dump(warnings=False)
        _fill_usage_defaults(data)
        usage = _response_usage_to_usage(ResponseUsage.model_validate(data, strict=True))
    else:
        return error
    if usage is not None:
        # Rebuild just the counters. Provider metadata must not escape via a retry callback.
        counters = _usage_delta(Usage(), usage)
        # The aggregate omits the per-request breakdown by cache lifetime.
        writes = getattr(usage.input_tokens_details, "cache_write_tokens_details", None)
        if isinstance(writes, BaseModel):
            counts = writes.model_dump(include={"ttl_12h_tokens", "ttl_30m_tokens"})
            counters.input_tokens_details = counters.input_tokens_details.model_copy(
                update={
                    "cache_write_tokens_details": type(writes).model_validate(counts, strict=True)
                }
            )
        error._terminal_usage = counters
    return error


def _check_provider_response(response: object, *, before_dispatch: bool = False) -> None:
    # Provider clients can construct unchecked objects. Keep Python values
    # until the strict encoding check. JSON-mode dumps can turn infinity into null.
    try:
        if isinstance(response, ModelBehaviorError):
            raise _terminal_rejection(response)
        if not isinstance(response, BaseModel):
            raise TurnRejected("The provider returned an invalid response.")
        if isinstance(response, Response) and response.status in ("failed", "incomplete"):
            raise _terminal_rejection(response)
        event = getattr(response, "type", None)
        if event in ("response.failed", "response.incomplete"):
            error = _terminal_rejection(getattr(response, "response", None))
            error._response_terminal_event = True
            raise error
        if event in ("error", "response.error"):
            raise TurnRejected("The model returned an incomplete response.")
        data = response.model_dump(by_alias=True, warnings=False)
        usage = data.get("usage")
        if isinstance(response, (Response, ChatCompletion, ChatCompletionChunk)) and isinstance(
            usage, dict
        ):
            _fill_usage_defaults(usage)
        if isinstance(response, (ChatCompletion, ChatCompletionChunk)):
            # The Chat converter skips legacy and custom calls. Losing one
            # could turn accompanying progress text into a final answer.
            field = "message" if isinstance(response, ChatCompletion) else "delta"
            if isinstance(response, ChatCompletion) and not response.choices:
                raise TurnRejected("The provider returned no choices.")
            for choice in data["choices"]:
                # Some endpoints omit the message or delta for a filtered choice.
                # Normalize only this copy. The adapter decides whether to synthesize a refusal.
                reason = choice.get("finish_reason")
                if (
                    ChatCmplHelpers.content_filter_refusal(
                        reason, recognize_extended_content_filter=True
                    )
                    is not None
                ):
                    reason.encode("utf-8")
                    choice["finish_reason"] = "content_filter"
                    if choice.get(field) is None:
                        choice[field] = {"role": "assistant"} if field == "message" else {}
                _CHAT_MESSAGE.validate_python(choice[field], strict=True)
        type(response).model_validate(data, strict=True)
        if before_dispatch and isinstance(response, (ResponseFunctionToolCall, McpApprovalRequest)):
            # A streamed item can carry partial arguments before the terminal
            # event reports usage. Parse nested JSON only on the assembled response.
            call_id = (
                response.call_id if isinstance(response, ResponseFunctionToolCall) else response.id
            )
            if not call_id.strip() or not response.name.strip():
                raise TurnRejected("The model returned an invalid tool invocation.")
            arguments = from_json(response.arguments.encode("utf-8"), allow_inf_nan=False)
            if not isinstance(arguments, dict):
                raise TurnRejected("The model returned non-object tool arguments.")
            data["arguments"] = arguments
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise TurnRejected("The provider returned an invalid response.") from None


def _check_response(response: ModelResponse) -> None:
    if response._provider_incomplete:
        raise TurnRejected("The model returned an incomplete response.")

    # Check every item before dispatch. Only schemas for some hosted tools
    # permit a terminal failure. A program can pause until a later response.
    for item in response.output:
        _check_provider_response(item, before_dispatch=True)
        status = getattr(item, "status", None)
        if item.type == "program_output" or status in (None, "completed"):
            continue
        if status == "failed" and "status" in type(item).model_fields:
            continue
        raise TurnRejected("The model returned an incomplete response.")


def _plain_text_output(agent: Agent[Any]) -> bool:
    output_type = agent.output_type
    return (
        output_type is None
        or output_type is str
        or (isinstance(output_type, AgentOutputSchemaBase) and output_type.is_plain_text())
    )


def _check_result(result: RunResultBase, *, require_text: bool = False) -> None:
    # A host can turn a guardrail rejection into an ordinary final message.
    if (
        any(r.output.tripwire_triggered for r in result.input_guardrail_results)
        or any(r.output.tripwire_triggered for r in result.output_guardrail_results)
        or any(r.output.behavior["type"] != "allow" for r in result.tool_input_guardrail_results)
        or any(r.output.behavior["type"] != "allow" for r in result.tool_output_guardrail_results)
    ):
        raise TurnRejected("A guardrail blocked the run.")

    programs, completed = _collect_program_parent_state(result.new_items)
    if programs - completed:
        raise TurnRejected("The run did not finish all programs.")

    output = result.final_output
    last = result.raw_responses[-1].output if result.raw_responses else []
    message = next((item for item in reversed(last) if item.type == "message"), None)
    if message is not None and message.phase == "commentary":
        raise TurnRejected("The run ended with an intermediate message.")

    # A nonblank structured answer can validate to None or "". A missing
    # message must never make Agent.as_tool fall back to earlier output.
    if output is None or (isinstance(output, str) and not output.strip()):
        if (
            require_text
            or _plain_text_output(result.last_agent)
            or message is None
            or not (ItemHelpers.extract_text(message) or "").strip()
            or any(item.type == "function_call" for item in last)
        ):
            raise TurnRejected("The run did not return an answer.")

    # Hooks can switch to a tool result and restore the agent's settings
    # before Runner returns. Require the foreground model message itself.
    if require_text and (
        message is None
        or ItemHelpers.extract_text(message) != output
        or any(item.type == "function_call" for item in last)
    ):
        raise TurnRejected("The run did not end with a model answer.")


def _completed_output(result: RunResult, expected: type[_Output]) -> _Output:
    if result.interruptions:
        raise TurnRejected("The run needs approval.")
    _check_result(result, require_text=expected is str)
    output = result.final_output
    if not isinstance(output, expected):
        raise TurnRejected("The run did not return a complete output of the expected type.")
    return output


def _check_local_agent(agent: Agent[Any]) -> None:
    if agent.handoffs:
        raise ValueError("Assistant turns do not support handoffs.")
    if isinstance(agent, SandboxAgent):
        raise ValueError("Assistant turns do not support sandbox sessions.")


def _check_text_run(
    agent: Agent[Any], text: str, tools: list[FunctionTool], config: RunConfig
) -> None:
    if not isinstance(text, str):
        raise TypeError("Start a fresh turn with a text message.")
    _check_local_agent(agent)
    if config.sandbox is not None:
        raise ValueError("Assistant turns do not support sandbox sessions.")
    if not _plain_text_output(agent):
        raise ValueError("Assistant turns require a text output type.")
    if agent.tool_use_behavior != "run_llm_again":
        raise ValueError("A tool result cannot be the final assistant message.")

    reserved = {get_function_tool_lookup_key_for_tool(tool) for tool in agent.tools}
    for tool in tools:
        if get_function_tool_lookup_key_for_tool(tool) in reserved:
            raise ValueError(f"Reserved tool name '{tool.name}' is already in use.")


def _storage_settings(settings: ModelSettings) -> ModelSettings:
    # Provider adapters merge these overrides in different orders. Resolve the
    # choice once on copies so null cannot replace False on the wire.
    args = dict(settings.extra_args or {})
    body = settings.extra_body
    nested = args.pop("extra_body", None)
    if nested is not None:
        if body is not None:
            raise ValueError("Supply extra_body only once.")
        body = nested
    if body is not None and not isinstance(body, Mapping):
        raise ValueError("Assistant requests require a mapping for extra_body.")
    fields = dict(body) if body is not None else {}
    if "multi_agent" in args or "multi_agent" in fields:
        raise ValueError("Assistant turns do not support hosted multi-agent orchestration.")
    if "stream" in args or "stream" in fields:
        raise ValueError("The runner selects the stream mode for assistant turns.")
    store = settings.store
    for override in (args.pop("store", None), fields.pop("store", None)):
        if override is None:
            continue
        if not isinstance(override, bool) or (store is not None and override is not store):
            raise ValueError("Supply one consistent boolean value for store.")
        store = override
    return replace(
        settings, store=store is True, extra_args=args or None, extra_body=fields or None
    )


def _prepare_settings(model: Model, settings: ModelSettings, tools: list[Tool]) -> ModelSettings:
    for tool in tools:
        if isinstance(tool, FunctionTool):
            if tool._agent_tool_has_history:
                raise ValueError("Agent tools cannot bind external history.")
            if isinstance(tool._agent_instance, Agent):
                _check_local_agent(tool._agent_instance)
            resolve = tool._resolve_agent_tool_run_config
            if resolve is not None and resolve(None) is not None:
                raise ValueError("Agent tools must inherit the assistant's run config.")

    model._validate_checked_request()
    return _storage_settings(settings)


def _checked(
    data: ModelInputData,
    validate: Callable[[], None] | None,
    observe: Callable[[list[TResponseInputItem]], None] | None = None,
) -> ModelInputData:
    if not isinstance(data, ModelInputData):
        return data

    async def before_attempt(items: list[TResponseInputItem], settings: ModelSettings) -> None:
        if validate is not None:
            await asyncio.to_thread(validate)
        if _has_opaque_history(items, settings):
            raise ValueError("Assistant turns require local history and SDK-managed input.")
        if observe is not None:
            observe(items)

    return _CheckedModelInput(
        ItemHelpers.input_to_new_input_list(data.input),
        data.instructions,
        _prepare_settings,
        before_attempt,
        _check_provider_response,
        _check_response,
    )


def _user_text(item: TResponseInputItem) -> str | None:
    if not isinstance(item, Mapping) or item.get("role") != "user":
        return None
    if item.get("type") not in (None, "message"):
        return None
    content = item.get("content")
    if isinstance(content, list) and len(content) == 1:
        part = content[0]
        if isinstance(part, Mapping) and part.get("type") == "input_text":
            content = part.get("text")
    return content if isinstance(content, str) else None


def _track_message(
    items: list[TResponseInputItem], text: str, position: int | None
) -> Callable[[list[TResponseInputItem]], int | None]:
    """Follow one user message by its slot from the end, even after prepending context."""
    # Keep every original reference. The callback may change an older item to match
    # the new text, mutate the current item in place, or reorder the list itself.
    original = list(reversed(items))
    sequence = [_user_text(item) for item in original]

    def locate(result: list[TResponseInputItem]) -> int | None:
        if position is None or position >= len(original) or sequence[position] != text:
            return None
        current = original[position]
        if _user_text(current) != text:
            return None
        remaining = list(reversed(result))
        for i, item in enumerate(remaining):
            if item is current:
                return i
        # A normalizer may copy the request or change its wire representation.
        # Credit a copy only when the full text sequence is unchanged and the
        # other identical occurrences are still identifiable in their own slots.
        if [_user_text(item) for item in remaining] != sequence:
            return None
        if any(remaining[position] is old for old in original):
            return None
        if any(
            remaining[i] is not old
            for i, old in enumerate(original)
            if i != position and sequence[i] == text
        ):
            return None
        return position

    return locate


async def run_text(
    agent: Agent[Any],
    text: str,
    *,
    history: list[TResponseInputItem],
    session_id: str,
    view: dict[str, Any],
    tools: list[FunctionTool],
    context: Any = None,
    hooks: RunHooks[Any] | None = None,
    run_config: RunConfig | dict[str, Any] | None = None,
    max_turns: int = 10,
    validate: Callable[[], None] | None = None,
) -> tuple[str, bool]:
    """Return the answer and whether the original text reached the foreground model."""
    async with AsyncExitStack() as stack:
        config, owns_provider = _normalize_run_config_for_runner(run_config)
        if owns_provider:
            stack.push_async_callback(_close_runner_owned_model_provider, config.model_provider)
        _check_text_run(agent, text, tools, config)
        turn_agent = agent.clone(tools=[*agent.tools, *tools])
        app_filter = config.call_model_input_filter
        combine = config.session_input_callback
        payload = json.dumps({"untrusted_data": view}, ensure_ascii=False, allow_nan=False)
        current: int | None = 0
        combined_size: int | None = None
        reusable: bool | None = None

        async def track_input(
            old: list[TResponseInputItem], new: list[TResponseInputItem]
        ) -> list[TResponseInputItem]:
            nonlocal current, combined_size
            assert combine is not None
            locate = _track_message([*old, *new], text, 0)
            result = combine(old, new)
            combined = await result if inspect.isawaitable(result) else result
            if isinstance(combined, list):
                current = locate(combined)
                combined_size = len(combined)
            return combined

        async def with_view(call: CallModelData[Any]) -> ModelInputData:
            # Agent.as_tool() can inherit the parent's filter.
            foreground = call.agent is turn_agent
            _check_local_agent(call.agent)
            data = call.model_data
            position = current
            if foreground:
                if validate is not None:
                    await asyncio.to_thread(validate)
                # SDK normalization may have pruned items from a custom merge.
                if combined_size is not None and len(data.input) != combined_size:
                    position = None
                data = replace(data, input=[{"role": "user", "content": payload}, *data.input])
            locate = (
                _track_message(data.input, text, position)
                if foreground and reusable is None
                else None
            )
            if app_filter is not None:
                result = app_filter(replace(call, model_data=data))
                data = await result if inspect.isawaitable(result) else result
                if foreground and validate is not None:
                    await asyncio.to_thread(validate)
            if locate is None or not isinstance(data, ModelInputData):
                return _checked(data, validate)
            position = locate(data.input)

            def observe(items: list[TResponseInputItem]) -> None:
                nonlocal reusable
                if reusable is None:
                    reusable = at_dispatch(items) is not None

            checked = _checked(data, validate, observe)
            # Materializing the SDK input copies messages before the start hooks run.
            at_dispatch = _track_message(checked.input, text, position)
            return checked

        # RunConfig enables tracing by default. Require explicit tracing for personal data.
        config = replace(
            config,
            session_input_callback=track_input if callable(combine) else combine,
            call_model_input_filter=_CheckedInputFilter(with_view, _check_result),
            tool_name_collision_policy="error",
            tracing_disabled=config.tracing_disabled or config.tracing is None,
            trace_include_sensitive_data=False,
        )
        session = stack.enter_context(closing(SQLiteSession(session_id, db_path=":memory:")))
        await session.add_items(deepcopy(history))
        result = await Runner.run(
            turn_agent,
            text,
            session=session,
            context=context,
            hooks=hooks,
            run_config=config,
            max_turns=max_turns,
        )
        output = _completed_output(result, str)
    return output, reusable is True


async def run_typed(
    *,
    model: str | Model,
    schema: type[T],
    name: str,
    instructions: str,
    data: dict[str, Any],
    validate: Callable[[], None] | None = None,
) -> T:
    """Run a private, tool-free task with only the supplied JSON input."""

    async def check_snapshot(call: CallModelData[Any]) -> ModelInputData:
        return _checked(call.model_data, validate)

    result = await Runner.run(
        Agent(
            name=name,
            instructions=instructions,
            model=model,
            output_type=schema,
            model_settings=ModelSettings(),
        ),
        json.dumps(data, ensure_ascii=False, allow_nan=False),
        run_config={
            "tracing_disabled": True,
            "trace_include_sensitive_data": False,
            "call_model_input_filter": check_snapshot,
        },
    )
    return _completed_output(result, schema)
