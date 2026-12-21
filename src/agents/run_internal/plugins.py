"""Compose installed callbacks at the runner's existing authority boundaries."""

from __future__ import annotations

import asyncio
import copy
import inspect
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from openai.types.responses import ResponseFunctionToolCall

from .._public_agent import get_public_agent
from .._tool_identity import get_explicit_function_tool_namespace
from ..agent import Agent
from ..exceptions import _is_error_data_redacted, _prepare_data_redacted_error
from ..items import ModelResponse
from ..logger import logger
from ..plugins import (
    ModelPatch,
    Plugin,
    PluginConflictError,
    PluginContext,
    PluginError,
    PluginEvent,
    PluginToolCall,
    ToolOutcome,
    _validate_plugins,
)
from ..run_config import ModelInputData, RunConfig
from ..run_context import RunContextWrapper
from ..tool import FunctionTool, _FunctionToolInvocationResult
from ..usage import Usage
from .run_cancellation import (
    _finish_after_cancellation,
    _in_run_scope,
    _raise_if_stopped,
    _run_with_cancellation,
)

if TYPE_CHECKING:
    from ..agent import AgentBase
    from ..models.interface import Model
    from ..result import RunResultStreaming
    from ..tool import Tool

T = TypeVar("T")
D = TypeVar("D")


@dataclass
class _Binding:
    plugin: Plugin[Any]
    state: dict[str, Any] = field(default_factory=dict)


class PluginRun:
    """Hold one Runner invocation's bindings, including across handoffs."""

    def __init__(
        self, config: RunConfig, agent: Agent[Any], *, streamed: bool, resume_turn: int | None
    ):
        self.streamed = streamed
        self.redact_cancellation = False
        self.stream: RunResultStreaming | None = None
        self.resumed = resume_turn is not None
        self.turn = resume_turn or 0
        self.report = config.on_plugin_event
        self.shared = tuple(_Binding(p) for p in _validate_plugins(config.plugins, run_level=True))
        self.agents: dict[int, tuple[Agent[Any], tuple[_Binding, ...]]] = {}
        self.bind(agent)

    def bind(self, agent: Agent[Any]) -> tuple[_Binding, ...]:
        key = id(agent)
        if known := self.agents.get(key):
            bindings = known[1]
            if len(bindings) != len(self.shared) + len(agent.plugins) or any(
                bindings[i].plugin is not p for i, p in enumerate(agent.plugins, len(self.shared))
            ):
                raise PluginError(
                    "Agent.plugins changed during a run. Use agent.clone(plugins=...)."
                )
            return bindings
        _validate_plugins([*(b.plugin for b in self.shared), *agent.plugins])
        bindings = (*self.shared, *(_Binding(p) for p in agent.plugins))
        # Keep a strong reference so that dynamically selected agents cannot reuse this ID.
        self.agents[key] = (agent, bindings)
        return bindings

    @contextmanager
    def activate(self, stream: RunResultStreaming | None = None) -> Iterator[None]:
        self.stream = stream
        token = _current.set(self)
        try:
            yield
        except asyncio.CancelledError as error:
            failure = _prepare_data_redacted_error(error) if self.redact_cancellation else error
            # A cancelled task has no exception for either reader to retrieve. A filter
            # must distinguish an interrupted source from a successful end of input.
            if (
                stream is not None
                and stream._cancel_mode != "immediate"
                and stream._stored_exception is None
                and any(bindings for _, bindings in self.agents.values())
            ):
                stream._stored_exception = failure
                stream._stored_failure_stage = None
            if failure is not error:
                raise failure from None
            raise
        finally:
            _current.reset(token)
            self.stream = None


_current: ContextVar[PluginRun | None] = ContextVar("agents_plugin_run", default=None)


def start_turn(turn: int) -> None:
    run = _current.get()
    if run is not None:
        run.turn = turn


def bind_plugins(agent: Agent[Any]) -> None:
    """Validate a known destination before calling the handoff handler."""
    run = _current.get()
    if run is not None:
        run.bind(agent)


def _active(
    agent: Agent[Any], wrapper: RunContextWrapper[Any]
) -> Iterator[tuple[Plugin[Any], PluginContext[Any]]]:
    run = _current.get()
    if run is not None:
        for binding in run.bind(agent):
            yield (
                binding.plugin,
                PluginContext(
                    wrapper.context, agent.name, run.turn, run.streamed, run.resumed, binding.state
                ),
            )


def _report(
    plugin: Plugin[Any],
    ctx: PluginContext[Any],
    hook: str,
    action: str,
    fields: tuple[str, ...] = (),
    *,
    settling_tool: bool = False,
) -> None:
    run = _current.get()
    if run is not None and run.report is not None:
        try:
            run.report(
                PluginEvent(
                    plugin.name, plugin.version, ctx.agent_name, ctx.turn, hook, action, fields
                )
            )
        except Exception:
            logger.warning("Plugin diagnostics callback failed.")
        # The app can request a stop from this callback, even if logging failed.
        if action not in ("failed", "blocked"):
            _check_stop(settling_tool=settling_tool)


def _error(plugin: Plugin[Any], hook: str, detail: str) -> PluginError:
    return PluginError(f"Plugin {plugin.name} {plugin.version} ({hook}): {detail}")


def validate_model_plugins(agent: Agent[Any], model: Model, tools: Sequence[Tool]) -> None:
    """Hosted responses cannot survive the pause required by a local approval."""
    run = _current.get()
    if run is None:
        return
    for binding in run.bind(agent):
        plugin = binding.plugin
        if plugin.require_approval is None:
            continue
        # Check the actual model and enabled tools after app and provider overrides.
        from ..extensions.experimental.hosted_multi_agent import OpenAIHostedMultiAgentModel

        if isinstance(model, OpenAIHostedMultiAgentModel) and any(
            isinstance(tool, FunctionTool) for tool in tools
        ):
            raise _error(
                plugin,
                "require_approval",
                "OpenAI hosted multi-agent cannot resume local tool approvals. "
                "Use a model that supports SDK approval interruptions or disable local functions.",
            )
        return


def _check_stop(*, settling_tool: bool = False) -> None:
    from .guardrails import input_guardrail_failure, raise_if_input_guardrail_rejected

    run = _current.get()
    stream = run.stream if run is not None else None
    if stream is not None and stream._cancel_mode == "immediate":
        raise asyncio.CancelledError
    try:
        _raise_if_stopped(settling_tool=settling_tool)
        raise_if_input_guardrail_rejected()
        if (failure := input_guardrail_failure()) is not None:
            raise failure
    except Exception as error:
        if stream is not None and stream._selected_failure is None:
            stream._record_run_loop_failure(error, "input_guardrail")
        raise


def active_plugin_check(agent: AgentBase[Any]) -> Callable[[], None] | None:
    """Only guard callbacks for agents bound to the active runner invocation."""
    run = _current.get()
    if run is not None:
        bound = run.agents.get(id(get_public_agent(agent)))
        if bound is not None and bound[1]:
            return _check_stop
    return None


def check_plugin_dispatch(agent: Agent[Any]) -> None:
    """Recheck a pending guardrail failure after app hooks or scheduling a new task."""
    run = _current.get()
    if run is not None and run.bind(agent):
        _check_stop()


async def _callback(
    plugin: Plugin[Any],
    ctx: PluginContext[Any],
    hook: str,
    callback: Callable[[PluginContext[Any], Any], Any],
    value: Any,
) -> Any:
    async def call() -> Any:
        _check_stop()
        result = callback(ctx, value)
        return await result if inspect.isawaitable(result) else result

    try:
        # A fresh stream has its own stop signal. A directly awaited run needs
        # an owner outside the callback even when the callback swallows cancellation.
        result = (
            await call() if ctx.streamed or _in_run_scope() else await _run_with_cancellation(call)
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        _check_stop()
        if _is_error_data_redacted(error):
            raise
        failure = error
    else:
        _check_stop()
        return result

    # Invoke diagnostics after leaving the handler. A logger can read the
    # active exception even when the event itself contains only metadata.
    action = "failed" if hook in ("before_model", "require_approval") else "blocked"
    _report(plugin, ctx, hook, action)
    raise _error(plugin, hook, "Callback failed.") from failure


def validate_server_history(agent: Agent[Any], *, guarded_handoffs: bool) -> None:
    """These hooks require the client to own the entire conversation."""
    run = _current.get()
    if run is None:
        return
    for binding in run.bind(agent):
        plugin = binding.plugin
        if (
            (not run.streamed and plugin.wrap_model is not None)
            or plugin._filters_assistant_text
            or (guarded_handoffs and plugin.before_model is not None)
        ):
            raise _error(plugin, "model", "Use client-managed history for this hook.")


async def prepare_model_input(
    agent: Agent[Any],
    context: RunContextWrapper[Any],
    request: ModelInputData,
    *,
    server_managed: bool,
    guarded_handoffs: bool,
) -> ModelInputData:
    if server_managed:
        validate_server_history(agent, guarded_handoffs=guarded_handoffs)
    owners: dict[str, Plugin[Any]] = {}
    additions: list[str] = []
    for plugin, ctx in _active(agent, context):
        if plugin.before_model is None:
            continue
        patch = await _callback(
            plugin, ctx, "before_model", plugin.before_model, copy.deepcopy(request)
        )
        if patch is None:
            continue
        if not isinstance(patch, ModelPatch):
            raise _error(plugin, "before_model", "Return a ModelPatch or None.")
        fields: list[str] = []
        for name in ("instructions", "input"):
            if getattr(patch, name) is None:
                continue
            if prior := owners.get(name):
                action = "Keep only one writer."
                if name == "instructions":
                    action = "Keep one writer or use append_instructions for additive changes."
                raise PluginConflictError(
                    f"Plugins {prior.name} {prior.version} and {plugin.name} {plugin.version} "
                    f"both replace {name} on turn {ctx.turn}. {action}"
                )
            owners[name] = plugin
            fields.append(name)
        if patch.instructions is not None:
            request.instructions = patch.instructions
        if patch.input is not None:
            request.input = copy.deepcopy(patch.input)
        if patch.append_instructions is not None:
            fields.append("append_instructions")
            additions.append(patch.append_instructions)
        if fields:
            _report(plugin, ctx, "before_model", "patched", tuple(fields))
    if additions:
        request.instructions = "\n".join(filter(None, [request.instructions, *additions]))
    return request


def _call(tool: FunctionTool, call: ResponseFunctionToolCall) -> PluginToolCall:
    return PluginToolCall(
        tool.name, get_explicit_function_tool_namespace(tool), call.call_id, call.arguments, tool
    )


async def require_approval(
    agent: Agent[Any],
    context: RunContextWrapper[Any],
    tool: FunctionTool,
    call: ResponseFunctionToolCall,
    stopped: Callable[[], bool] | None,
) -> bool:
    for plugin, ctx in _active(agent, context):
        if plugin.require_approval is None:
            continue
        if stopped is not None and stopped():
            raise asyncio.CancelledError
        required = await _callback(
            plugin, ctx, "require_approval", plugin.require_approval, _call(tool, call)
        )
        # A policy may finish cleanup after its stream is gone. The batch still owns
        # the stop and no tool receipt exists yet that could be allowed to settle.
        if stopped is not None and stopped():
            raise asyncio.CancelledError
        if not isinstance(required, bool):
            raise _error(plugin, "require_approval", "Return a boolean.")
        if required:
            _report(plugin, ctx, "require_approval", "requested")
            return True
    return False


async def notify_plugins(
    agent: Agent[Any],
    context: RunContextWrapper[Any],
    hook: Literal["on_agent_start", "on_model_event", "before_handoff", "before_output"],
    value: Any,
) -> None:
    if hook == "before_handoff":
        check_plugin_dispatch(agent)
    for plugin, ctx in _active(agent, context):
        callback = getattr(plugin, hook)
        if callback is None:
            continue
        result = await _callback(plugin, ctx, hook, callback, copy.deepcopy(value))
        if result is not None:
            raise _error(plugin, hook, "Return None to continue or raise to block.")
        if hook != "on_model_event":
            _report(plugin, ctx, hook, "continued")


async def _around(
    chain: Sequence[
        tuple[
            Plugin[Any],
            PluginContext[Any],
            Callable[[PluginContext[Any], D, Callable[[], Awaitable[T]]], Awaitable[T]],
        ]
    ],
    hook: str,
    describe: Callable[[], D],
    invoke: Callable[[], Awaitable[T]],
    expected: type[T],
    tool_stopped: Callable[[], bool] | None = None,
) -> T:
    settling_tool = False

    def check_dispatch(*, receipt: bool = False) -> None:
        _check_stop(settling_tool=receipt)
        if not receipt and tool_stopped is not None and tool_stopped():
            raise asyncio.CancelledError

    async def dispatch(index: int) -> T:
        nonlocal settling_tool
        check_dispatch()
        if index == len(chain):
            result = await invoke()
            # Only a real tool receipt can use the batch's permission to settle.
            settling_tool = tool_stopped is not None
            return result
        owner = asyncio.current_task()
        plugin, ctx, callback = chain[index]
        used = closed = False
        downstream: BaseException | None = None

        def check_downstream(*, failed: bool) -> None:
            if downstream is not None and (
                isinstance(downstream, asyncio.CancelledError)
                or not isinstance(downstream, Exception)
                or (failed and _is_error_data_redacted(downstream))
            ):
                raise downstream from None
            check_dispatch(receipt=settling_tool and not failed)

        async def call_next() -> T:
            nonlocal used, downstream
            if used or closed or asyncio.current_task() is not owner:
                raise _error(plugin, hook, "Await call_next() once inside the callback's task.")
            used = True
            try:
                return await dispatch(index + 1)
            except BaseException as error:
                downstream = error
                # Another task can cancel the caller while this plugin is cleaning up.
                # Its cancellation traceback must honor the same data policy.
                if _is_error_data_redacted(error) and (run := _current.get()) is not None:
                    run.redact_cancellation = True
                    if run.stream is not None:
                        run.stream._redact_plugin_cancellation = True
                raise

        failure: Exception | None = None
        try:
            result = await callback(ctx, describe(), call_next)
        except (Exception, asyncio.CancelledError) as error:
            if error is downstream:
                # A transparent wrapper leaves failure selection to the caller.
                raise
            if isinstance(error, asyncio.CancelledError):
                _check_stop()
            check_downstream(failed=True)
            if isinstance(error, (PluginError, asyncio.CancelledError)) or _is_error_data_redacted(
                error
            ):
                raise
            failure = error
        finally:
            closed = True
        if failure is not None:
            _report(plugin, ctx, hook, "failed")
            raise _error(plugin, hook, "Callback failed.") from failure
        check_downstream(failed=False)
        if not isinstance(result, expected):
            raise _error(plugin, hook, f"Return a {expected.__name__}.")
        action = "recovered" if downstream is not None else "continued" if used else "replaced"
        _report(plugin, ctx, hook, action, settling_tool=settling_tool)
        return result

    # The tool batch already owns cancellation, including receipt settlement.
    # Only a directly awaited model chain needs a separate cancellation owner.
    if tool_stopped is not None or _in_run_scope():
        return await dispatch(0)
    return await _run_with_cancellation(lambda: dispatch(0))


async def invoke_tool(
    agent: Agent[Any],
    context: RunContextWrapper[Any],
    tool: FunctionTool,
    call: ResponseFunctionToolCall,
    invoke: Callable[[], Awaitable[_FunctionToolInvocationResult]],
    begin_settlement: Callable[[], None],
    stopped: Callable[[], bool],
) -> _FunctionToolInvocationResult:
    # Nested calls and MCP tools own separate continuation and authorization protocols.
    if tool._is_agent_tool or tool._mcp_tool_binding is not None:
        return await invoke()
    chain = [(p, ctx, p.wrap_tool) for p, ctx in _active(agent, context) if p.wrap_tool is not None]
    # The public agent excludes tools that are bound to a live sandbox session.
    if not chain or not any(tool is t for t in agent._configured_tools()):
        return await invoke()
    default_error: ToolOutcome | None = None

    async def handler() -> ToolOutcome:
        nonlocal default_error
        result = await invoke()
        # A wrapper can suspend after the backend has already performed the action.
        begin_settlement()
        outcome = ToolOutcome(result.output, result.is_sdk_generated_error)
        if result.is_sdk_generated_error:
            default_error = outcome
        return outcome

    outcome = await _around(
        chain, "wrap_tool", lambda: _call(tool, call), handler, ToolOutcome, tool_stopped=stopped
    )
    # Only the SDK's own unchanged failure output can bypass the tool's output schema.
    return _FunctionToolInvocationResult(
        outcome.output, is_sdk_generated_error=outcome is default_error
    )


async def invoke_model(
    agent: Agent[Any],
    context: RunContextWrapper[Any],
    request: ModelInputData,
    invoke: Callable[[], Awaitable[ModelResponse]],
) -> ModelResponse:
    chain = [
        (p, ctx, p.wrap_model) for p, ctx in _active(agent, context) if p.wrap_model is not None
    ]
    if not chain:
        return await invoke()
    provider_response: ModelResponse | None = None

    async def handler() -> ModelResponse:
        nonlocal provider_response
        provider_response = await invoke()
        # A wrapper may edit its copy or return an entirely different response.
        return copy.deepcopy(provider_response)

    result = await _around(
        chain, "wrap_model", lambda: copy.deepcopy(request), handler, ModelResponse
    )
    # A skipped provider incurs no request. Failed attempts already recorded usage.
    # Use the same output path for every wrapper. In particular, do not decode
    # an edited dict into a new item only on skipped or recovered calls.
    response = (
        copy.copy(provider_response)
        if provider_response is not None
        else ModelResponse(output=[], usage=Usage(), response_id=None)
    )
    response.output = result.output
    return response


async def read_text(
    source: AsyncGenerator[str, None], interrupt: Callable[[], bool]
) -> AsyncGenerator[str, None]:
    """Run pulls and cleanup in one context, independently of reader cancellation."""
    # One outstanding request. Never pull the next chunk while the client is paused.
    requests: asyncio.Queue[asyncio.Future[str] | None] = asyncio.Queue(maxsize=1)

    async def serve() -> None:
        async with aclosing(source):
            while (request := await requests.get()) is not None:
                chunk = await anext(source, None)
                if chunk is None or request.cancelled():
                    return
                request.set_result(chunk)

    loop = asyncio.get_running_loop()
    worker = asyncio.create_task(serve())

    def stop() -> None:
        reply.cancel()
        if interrupt():
            worker.cancel()

    try:
        while True:
            reply: asyncio.Future[str] = loop.create_future()
            requests.put_nowait(reply)
            await asyncio.wait((worker, reply), return_when=asyncio.FIRST_COMPLETED)
            if worker.done():
                break
            try:
                yield reply.result()
            except GeneratorExit:
                requests.put_nowait(None)
                await asyncio.wait((worker,))
                break
        worker.result()
    except asyncio.CancelledError as error:
        # A filter finalizer cannot hide a reader's cancellation or expose buffered data.
        raise _prepare_data_redacted_error(error) from None
    finally:
        await _finish_after_cancellation(worker, stop)


@asynccontextmanager
async def _close_transform(stream: AsyncIterator[str]) -> AsyncIterator[None]:
    """Let the first failure survive the remaining filter cleanup."""
    failed = False
    try:
        yield
    except (Exception, asyncio.CancelledError):
        failed = True
        raise
    finally:
        # GeneratorExit alone means an explicit close. A failure here should
        # reach the client unless iteration or another finalizer already failed.
        try:
            if close := getattr(stream, "aclose", None):
                await close()
        except (Exception, asyncio.CancelledError):
            if not failed:
                raise


async def _transform_text(
    plugin: Plugin[Any],
    source: AsyncIterator[str],
    transform: Callable[[AsyncIterator[str]], AsyncIterator[str]],
) -> AsyncGenerator[str, None]:
    upstream_error: BaseException | None = None

    async def upstream() -> AsyncGenerator[str, None]:
        nonlocal upstream_error
        while True:
            try:
                item = await anext(source)
            except StopAsyncIteration:
                return
            except BaseException as error:
                upstream_error = error
                raise
            # Closing at this yield is normal, even when a filter stops early.
            yield item

    try:
        async with aclosing(upstream()) as incoming:
            outgoing = transform(incoming)
            async with _close_transform(outgoing):
                async for value in outgoing:
                    if upstream_error is not None:
                        raise upstream_error
                    if not isinstance(value, str):
                        raise _error(plugin, "transform_text", "Yield only text.")
                    yield value
                if upstream_error is not None:
                    raise upstream_error
    except (Exception, asyncio.CancelledError) as error:
        if upstream_error is not None:
            raise upstream_error from None
        if isinstance(error, (PluginError, asyncio.CancelledError)) or _is_error_data_redacted(
            error
        ):
            raise
        raise _error(plugin, "transform_text", "Stream callback failed.") from error


async def transform_text(
    source: AsyncIterator[str], plugins: Sequence[Plugin[Any]]
) -> AsyncGenerator[str, None]:
    async with AsyncExitStack() as stack:
        stream = source
        for plugin in plugins:
            if plugin.transform_text is not None:
                stream = _transform_text(plugin, stream, plugin.transform_text)
                await stack.enter_async_context(_close_transform(stream))
        async for item in stream:
            yield item
