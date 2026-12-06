from __future__ import annotations

import asyncio
import inspect
import json
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from copy import deepcopy
from dataclasses import dataclass, replace
from importlib import import_module
from pathlib import Path
from types import EllipsisType, ModuleType
from typing import TYPE_CHECKING, Any, Protocol

from typing_extensions import deprecated as _deprecated

from openai_agents.codex.approvals import ApprovalHandler, ApprovalRequest, _approve
from openai_agents.codex.environment import Environment, LocalEnvironment, _resolve_environment
from openai_agents.codex.errors import (
    EngineError,
    RunError,
    ToolError,
    _CallbackCancelled,
    _error_info,
)
from openai_agents.codex.events import (
    ItemCompleted,
    ResponseCompleted,
    RunEvent,
    TurnStarted,
    _drain,
    _parse_event,
    _turn_input,
)
from openai_agents.codex.hooks import _hook_config
from openai_agents.codex.items import RunItem
from openai_agents.codex.provider import ClassicProvider, ModelProvider, Provider, _provider
from openai_agents.codex.result import ConversationState, RunResult
from openai_agents.codex.sandbox import Sandbox
from openai_agents.codex.store import ConversationStore, _lock_conversation
from openai_agents.codex.stream import _next_turn_event, _turn_stream
from openai_agents.codex.tool import (
    FunctionTool,
    WebSearchTool,
    _InvalidToolArguments,
    _MCPResultTool,
    _with_numeric_tuple_items,
)
from openai_agents.codex.usage import ResponseUsage, TokenUsage, Usage

if TYPE_CHECKING:
    from openai_agents.codex.agent import Agent


class _NativeEngine(Protocol):
    def send(self, message: str) -> None: ...
    def receive(self) -> Awaitable[str]: ...
    def close(self) -> Awaitable[None]: ...


def _native() -> ModuleType:
    try:
        return import_module("openai_agents.codex._native")
    except ImportError as exc:
        raise EngineError(
            "Could not load Codex. Reinstall the openai-agents preview wheel for your platform."
        ) from exc


def codex_version() -> str:
    """Return the Codex version linked into this SDK."""
    return str(_native().codex_version)


class _Interrupted(RunError):
    def __init__(self, state: ConversationState) -> None:
        super().__init__("Turn interrupted", code="turn_aborted")
        self.state = state


@dataclass
class _Callbacks:
    functions: dict[str, FunctionTool]
    approve: ApprovalHandler | None


class _TurnControl:
    """Dispatch callbacks while continuing to read requests and cancellations."""

    def __init__(self) -> None:
        self.stopping = False
        self._engine: _NativeEngine | None = None
        self._request_id: int | None = None
        self.failure: BaseException | None = None
        self._pending: dict[str, asyncio.Task[None]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._tool_locks: dict[str, asyncio.Lock] = {}

    def bind(self, engine: _NativeEngine, request_id: int) -> None:
        self._engine = engine
        self._request_id = request_id
        if self.stopping:
            self._send_interrupt()

    def interrupt(self) -> None:
        if self.stopping:
            return
        self.stopping = True
        for key in list(self._pending):
            self.cancel(key)
        if self._engine is not None:
            self._send_interrupt()

    def _send_interrupt(self) -> None:
        assert self._engine is not None
        # The run reply acknowledges the stop. There is no second reader.
        _write(self._engine, {"method": "interrupt", "params": {"request_id": self._request_id}})

    def cancel(self, key: str) -> None:
        task = self._pending.pop(key, None)
        if task is not None:
            task.cancel()

    async def finish(self) -> None:
        for key in list(self._pending):
            self.cancel(key)
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        # A failed turn can close the native session before Python finishes forwarding its error.
        self._engine = None

    def dispatch(self, callbacks: _Callbacks, reply: dict[str, Any]) -> None:
        if self.stopping:
            return
        key = reply["id"]
        request = ApprovalRequest(**reply["params"])
        task = asyncio.create_task(self._respond(key, callbacks, request))
        self._pending[key] = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _respond(self, key: str, callbacks: _Callbacks, request: ApprovalRequest) -> None:
        # Even with an eager task factory, dispatch must register the task before it runs.
        await asyncio.sleep(0)
        assert self._engine is not None
        output: bool | dict[str, Any]
        try:
            if request.kind == "function_tool":
                # Keep function invocations ordered within each Codex thread.
                async with self._tool_locks.setdefault(request.thread_id, asyncio.Lock()):
                    output = await self._invoke(key, callbacks, request)
            else:
                output = await _approve(callbacks.approve, request)
            if key in self._pending:
                _write(self._engine, {"id": key, "result": output})
        except (Exception, asyncio.CancelledError) as error:
            if self._pending.pop(key, None) is not None:
                self.failure = error
                self.interrupt()
        finally:
            self._pending.pop(key, None)

    async def _invoke(
        self, key: str, callbacks: _Callbacks, request: ApprovalRequest
    ) -> dict[str, Any]:
        call = request.details
        tool = callbacks.functions.get(call["tool"])
        if call.get("namespace") or tool is None or tool.handler is None:
            raise EngineError(f"Unknown function tool {call['tool']!r}")
        if (
            tool.input_transform is not None
            or tool.output_transform is not None
            or tool.policy_timeout is not None
        ):
            return await self._invoke_with_policy(key, callbacks, request, tool)
        if tool.needs_approval:
            approved = await _approve(callbacks.approve, deepcopy(request))
            if not approved or key not in self._pending:
                return {
                    "success": False,
                    "contentItems": [{"type": "inputText", "text": "Rejected by application"}],
                }
        return await _call_function(
            tool,
            call["arguments"],
            request.call_id,
            recover_argument_errors=not tool.needs_approval,
        )

    async def _invoke_with_policy(
        self, key: str, callbacks: _Callbacks, request: ApprovalRequest, tool: FunctionTool
    ) -> dict[str, Any]:
        from openai_agents.codex._tool_policy import _apply_policy

        timeout = tool.policy_timeout if tool.policy_timeout is not None else 30.0
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        arguments = deepcopy(request.details["arguments"])
        if tool.input_transform is not None:
            arguments = await _apply_policy(
                tool.input_transform,
                arguments,
                deadline=deadline,
                tool_name=tool.name,
                call_id=request.call_id,
            )
            if not isinstance(arguments, dict):
                raise ToolError(
                    "Input policy must return arguments",
                    tool_name=tool.name,
                    call_id=request.call_id,
                )
            # Neither a retained policy value nor approval-handler mutation may
            # change the arguments after their approval.
            arguments = deepcopy(arguments)
        if tool.needs_approval:
            review = deepcopy(request)
            review.details["arguments"] = deepcopy(arguments)
            approved = False
            if callbacks.approve is not None:
                approved = await _apply_policy(
                    callbacks.approve,
                    review,
                    deadline=deadline,
                    tool_name=tool.name,
                    call_id=request.call_id,
                )
                if not isinstance(approved, bool):
                    raise ToolError(
                        "Approval policy must return a boolean",
                        tool_name=tool.name,
                        call_id=request.call_id,
                    )
            if not approved:
                return {
                    "success": False,
                    "contentItems": [{"type": "inputText", "text": "Rejected by application"}],
                }

        def check() -> None:
            if key not in self._pending or self.stopping or loop.time() >= deadline:
                raise ToolError(
                    "Function tool policy expired", tool_name=tool.name, call_id=request.call_id
                )

        check()
        output = None
        cancelled = False
        try:
            output = await _call_function(tool, arguments, request.call_id, check=check)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            pass
        if cancelled:
            # Preserve cancellation without leaking a handler's message or exception chain.
            raise asyncio.CancelledError
        if output is None:
            # Handler failures can include data that an output policy would have
            # removed. Raise outside the handler's exception context.
            raise ToolError("Function tool failed", tool_name=tool.name, call_id=request.call_id)
        if tool.output_transform is not None:
            text = await _apply_policy(
                tool.output_transform,
                output["contentItems"][0].pop("text"),
                deadline=loop.time() + timeout,
                tool_name=tool.name,
                call_id=request.call_id,
            )
            if not isinstance(text, str):
                del text  # An invalid return value may still contain the unfiltered output.
                raise ToolError(
                    "Output policy must return text", tool_name=tool.name, call_id=request.call_id
                )
            output["contentItems"][0]["text"] = text
        return output


@_deprecated("Use agent.run(), agent.stream(), or agent.session().", category=None)
class Engine:
    """Deprecated. Use `agent.run()` or `agent.stream()` for one turn.

    Use `agent.session()` for a live conversation and `openai_agents.codex.codex_version()`
    to check the embedded runtime version.
    """

    def __init__(self) -> None:
        self._provider: Provider | None = None
        self.codex_version: str | None = None
        self._native: _NativeEngine | None = None
        self._request_id = 0
        self._busy = False

    async def __aenter__(self) -> Engine:
        if self._native is not None or self._busy:
            raise EngineError("Engine is already open")
        if isinstance(self._provider, ClassicProvider):
            from ._python_engine import _PythonEngine

            self._native = _PythonEngine(self._provider)
            return self
        native = _native()
        try:
            executable = import_module("codex_cli_bin").bundled_codex_path()
            self._native = native.Engine(executable)
        except (ImportError, OSError, RuntimeError) as exc:
            raise EngineError(f"Codex startup failed: {exc}") from exc
        self.codex_version = native.codex_version
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._close()

    async def _close(self) -> None:
        native, self._native = self._native, None
        if native is not None:
            try:
                await native.close()
            except RuntimeError as exc:
                raise EngineError(f"Codex shutdown failed: {exc}") from exc

    async def run(
        self,
        agent: Agent,
        input: str | None = None,
        *,
        text: str | None = None,
        environment: Environment | EllipsisType = ...,
        workspace: str | os.PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        state: ConversationState | None = None,
        store: ConversationStore | None = None,
        conversation_id: str | None = None,
        provider: ModelProvider | None = None,
    ) -> RunResult:
        """Deprecated. Use `await agent.run(prompt)` and see `Agent.run` for keyword migrations.

        provider accepts endpoint ModelProvider settings only. Classic Python models
        use Agent.run, Agent.stream or Agent.session with ClassicProvider.
        """
        text = _turn_input(input, text)
        return await _drain(
            self.stream(
                agent,
                text,
                environment=environment,
                workspace=workspace,
                sandbox=sandbox,
                state=state,
                store=store,
                conversation_id=conversation_id,
                provider=provider,
            )
        )

    @_turn_stream
    async def stream(
        self,
        agent: Agent,
        input: str | None = None,
        *,
        text: str | None = None,
        environment: Environment | EllipsisType = ...,
        workspace: str | os.PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        state: ConversationState | None = None,
        store: ConversationStore | None = None,
        conversation_id: str | None = None,
        provider: ModelProvider | None = None,
    ) -> AsyncGenerator[RunEvent, None]:
        """Deprecated. Use `agent.stream(prompt)` and see `Agent.stream` for keyword migrations.

        provider accepts endpoint ModelProvider settings only. Classic Python models
        use Agent.run, Agent.stream or Agent.session with ClassicProvider.
        Closing this stream early shuts down the engine.
        """
        text = _turn_input(input, text)
        if self._busy:
            raise EngineError("Engine is already busy")
        self._busy = True
        result = None
        try:
            async with _lock_conversation(store, conversation_id, state) as conversation:
                target = _resolve_environment(environment, workspace, sandbox)
                callbacks, _ = await self._open_session(
                    agent, target, conversation.state, provider=_provider(provider)
                )
                async with aclosing(self._stream_turn(text, callbacks)) as events:
                    while True:
                        event = await _next_turn_event(events)
                        if isinstance(event, (RunResult, RunError, _CallbackCancelled)):
                            result = event
                            break
                        yield event
                await self._request("close", {})
                conversation.state = result.state
                if conversation_id is not None and result.state is not None:
                    result.state["session_id"] = conversation_id
        except Exception as error:
            if isinstance(result, (RunError, _CallbackCancelled)):
                raise error from result
            raise
        finally:
            self._busy = False
        if isinstance(result, (RunError, _CallbackCancelled)):
            raise result
        yield result

    async def _open_session(
        self,
        agent: Agent,
        environment: Environment | EllipsisType,
        state: ConversationState | None,
        *,
        save_settings: bool = False,
        provider: Provider | None = None,
    ) -> tuple[_Callbacks, ConversationState | None]:
        # Keep omission distinct from explicit None until resume checks have run.
        if environment is ...:
            environment = None
        provider = _provider(provider if provider is not None else agent.provider)
        python = isinstance(provider, ClassicProvider)
        if python != isinstance(self._provider, ClassicProvider):
            raise RunError(
                "Open Python models through Agent.session/run/stream", code="unsupported_model"
            )
        if state is not None and ("python_model" in state) != python:
            raise RunError(
                "Resume requires the original model runtime", code="session_bindings_required"
            )
        params, functions = _prepare_session(agent, environment, state, python=python)
        provider_identity = None
        if isinstance(provider, ClassicProvider):
            from ._python_engine import _check_state

            provider_identity = provider._identity(agent.model)
            if state is not None:
                try:
                    _check_state(state)
                except (RunError, TypeError, ValueError, KeyError, AttributeError):
                    valid = False
                else:
                    valid = True
                if not valid:
                    # Do not retain private validation inputs through __context__.
                    raise RunError("Invalid Python model history", code="invalid_state")
        elif provider is not None:
            params["provider"] = {"base_url": provider.base_url, "api_key": provider.api_key}
        if provider is not None:
            from openai_agents.codex.agent import _AgentToolHandler

            for name, tool in functions.items():
                if isinstance(tool.handler, _AgentToolHandler):
                    # Keep the reusable tool and its policies independent of any one session.
                    bound = tool.handler.bind(provider)
                    functions[name] = replace(tool, handler=bound._handler_for_call(None))
        self._settings = None
        if state is not None:
            if "_step_context" in state:
                from openai_agents.experimental._step_context import expand_context

                state = ConversationState(await expand_context(self, params))
                params["state"] = state
            saved = state.get("sdk_settings")
            saved_version = saved.get("version") if isinstance(saved, dict) else None
            if python and (type(saved_version) is not int or saved_version != 3):
                raise RunError("Invalid Python session settings", code="invalid_state")
            protected = saved_version in (2, 3)
            if protected or state.get("version") in (2, 3):
                from openai_agents.codex._settings import SessionSettings

                if not protected or (not python and state.get("version") != saved_version):
                    raise RunError("Invalid policy snapshot", code="invalid_state")
                settings = SessionSettings.read(saved, python=python)
                if python and settings.provider_identity != provider_identity:
                    raise RunError(
                        "Resume requires the original provider route and capabilities",
                        code="session_bindings_required",
                    )
                if settings.version == 2 and not settings.tool_policies:
                    raise RunError("Missing tool policy requirements", code="invalid_state")
                if settings.version == 3 and provider is None:
                    raise RunError(
                        "Supply provider= to resume this session", code="session_bindings_required"
                    )
                settings.bind(agent)
                # Only a binding-aware reader may unwrap this snapshot for the
                # native version-1 reader. Keep the caller's checkpoint intact.
                if not python:
                    params["state"] = {**state, "version": 1}
        if (
            save_settings
            or provider is not None
            or (state is not None and "sdk_settings" in state)
            or any(
                t.input_transform is not None
                or t.output_transform is not None
                or t.policy_timeout is not None
                for t in functions.values()
            )
        ):
            from openai_agents.codex._settings import settings_for

            self._settings = settings_for(
                agent,
                environment,
                provider_required=provider is not None,
                provider_identity=provider_identity,
            )
        callbacks = _Callbacks(functions, agent.approval_handler)
        opened = await self._request("open", params)
        snapshot: dict[str, Any] = state or {}
        self._session_id = snapshot.get("session_id", opened["thread_id"])
        return callbacks, state

    def _save_settings(self, state: dict[str, Any]) -> None:
        if self._settings is not None:
            state["sdk_settings"] = deepcopy(self._settings)
            if not state.get("python_model") and self._settings["version"] in (2, 3):
                # Older explicit-state readers skip sdk_settings. Their native
                # version gate must reject snapshots that require live bindings.
                state["version"] = self._settings["version"]

    def _turn_state(self, state: dict[str, Any]) -> ConversationState:
        self._save_settings(state)
        if self._session_id != state["thread_id"]:
            state["session_id"] = self._session_id
        return ConversationState(state)

    async def _request(self, method: str, params: dict[str, Any]) -> Any:
        try:
            native = self._start_request(method, params)
            return self._result(await _receive(native))
        except RunError:
            raise
        except BaseException:
            await self._close()
            raise

    def _start_request(self, method: str, params: dict[str, Any]) -> _NativeEngine:
        native = self._native
        if native is None:
            raise EngineError("Engine is closed. Open it with 'async with Engine()'.")
        self._request_id += 1
        _write(native, {"id": self._request_id, "method": method, "params": params})
        return native

    def _result(self, reply: dict[str, Any]) -> Any:
        if reply.get("id") != self._request_id:
            raise EngineError("Unexpected engine response ID")
        if "error" in reply:
            failure = reply["error"]
            code, details = _error_info(failure.get("data"))
            raise RunError(failure["message"], code=code, details=details)
        if "result" not in reply:
            raise EngineError("Missing engine result")
        return reply["result"]

    async def _stream_turn(
        self, text: str, callbacks: _Callbacks, control: _TurnControl | None = None
    ) -> AsyncGenerator[RunEvent, None]:
        items: list[RunItem] = []
        responses: list[ResponseUsage] = []
        turn_id = None
        usage = Usage(responses=responses)
        finished = False
        try:
            native = self._start_request("run", {"text": text})
            if control is None:
                control = _TurnControl()
            control.bind(native, self._request_id)
            while True:
                if self._native is not native:
                    raise EngineError("Engine closed during the turn")
                reply = await _receive(native)
                if reply.get("method") == "callback/request":
                    control.dispatch(callbacks, reply)
                    continue
                if reply.get("method") == "callback/cancel":
                    control.cancel(reply["params"]["id"])
                    continue
                if "method" not in reply:
                    break
                event = _parse_event(reply["method"], reply["params"])
                if isinstance(event, TurnStarted):
                    turn_id = event.turn_id
                elif isinstance(event, ItemCompleted):
                    items.append(event.item)
                elif isinstance(event, ResponseCompleted):
                    responses.append(event.response)
                yield event

            callback_cancelled = isinstance(self._provider, ClassicProvider) and isinstance(
                control.failure, asyncio.CancelledError
            )
            if control.failure is not None and not callback_cancelled:
                raise control.failure
            data = self._result(reply)
            state = self._turn_state(data["state"])
            if data.get("interrupted") and control.stopping:
                # An immediate stop can precede the turn/started notification.
                if turn_id is not None and turn_id != data["turn_id"]:
                    raise EngineError("Unexpected interrupted turn")
                turn_id = data["turn_id"]
                if callback_cancelled:
                    # The reader must commit the consumed ID before propagating
                    # cancellation. Do not surface the callback's private exception.
                    finished = True
                    raise _CallbackCancelled(state)
                raise _Interrupted(state)
            if turn_id is None or data["turn_id"] != turn_id:
                raise EngineError("Unexpected completed turn")
            counts = data["thread_usage"]
            usage = Usage(
                responses=responses,
                thread=TokenUsage(**counts) if counts is not None else None,
                model_context_window=data["model_context_window"],
            )
            result = _turn_result(data, items, usage, state)
            finished = True
        except RunError as failure:
            finished = control is None or control.failure is None
            if isinstance(self._provider, ClassicProvider) and not isinstance(
                failure, _Interrupted
            ):
                from ._python_engine import _PythonEngine

                if isinstance(self._native, _PythonEngine):
                    # A later failure must not make a started callback eligible for replay.
                    checkpoint = self._native.checkpoint_after_call()
                    if checkpoint is not None:
                        failure.state = self._turn_state(checkpoint)
                        failure._has_tool_checkpoint = True
                        finished = True
            failure.turn_id = turn_id
            failure.new_items = items
            failure.usage = usage
            raise
        except (KeyError, TypeError, ValueError, OSError) as error:
            raise EngineError(f"Engine exchange failed: {error}") from error
        finally:
            if control is not None:
                await control.finish()
            if not finished:
                await self._close()
        yield result


def _turn_result(
    data: dict[str, Any], items: list[RunItem], usage: Usage, state: ConversationState
) -> RunResult:
    if "refusal" in data:
        refusal = data["refusal"]
        if refusal["code"] != "cyber_policy":
            raise EngineError("Unexpected terminal refusal")
        error = RunError(
            refusal["message"],
            code=refusal["code"],
            details={"response_id": refusal["response_id"]},
        )
        error.turn_id = data["turn_id"]
        error.new_items = items
        error.usage = usage
        error.state = state
        raise error
    return RunResult(
        turn_id=data["turn_id"],
        final_output=data["final_output"],
        new_items=items,
        usage=usage,
        state=state,
    )


def _model_parameters(tool: FunctionTool) -> dict[str, Any]:
    original = tool.parameters
    if tool._decorated_handler() is None:
        return original
    candidate = _with_numeric_tuple_items(original)
    if candidate != original and _native().tool_schema_survives_compaction(json.dumps(candidate)):
        return candidate
    return original


def _prepare_session(
    agent: Agent,
    environment: Environment,
    state: ConversationState | None,
    *,
    python: bool = False,
) -> tuple[dict[str, Any], dict[str, FunctionTool]]:
    if python and (
        environment is not None
        or agent.guardian
        or agent.hooks
        or agent.subagents
        or agent.instructions_mode != "custom"
        or agent.approval_policy == "untrusted"
    ):
        raise RunError(
            "Python models cannot enforce executors, Guardian, hooks, native subagents, "
            "Codex prompts or untrusted-action approval; use an authorized compatible route",
            code="unsupported_model",
        )
    functions: dict[str, FunctionTool] = {}
    web_search = False
    for tool in agent.tools:
        if isinstance(tool, WebSearchTool):
            web_search = True
        elif isinstance(tool, FunctionTool):
            if tool.name in functions:
                raise ValueError(f"Duplicate function tool {tool.name!r}")
            if tool.handler is None:
                raise ValueError(f"Function tool {tool.name!r} needs a handler")
            functions[tool.name] = tool
        else:
            raise TypeError(f"Unsupported tool: {type(tool).__name__}")

    if python and (
        web_search
        or any(f.defer_loading or isinstance(f, _MCPResultTool) for f in functions.values())
    ):
        raise RunError(
            "Python models require direct SDK function tools; hosted, MCP result "
            "conversion and deferred tools are unavailable",
            code="unsupported_model",
        )
    policy = agent.approval_policy
    if policy is None:
        policy = "on-request" if agent.guardian or agent.approval_handler is not None else "never"
    if policy not in ("never", "on-request", "untrusted"):
        raise ValueError(f"Unknown approval policy {policy!r}")
    if agent.instructions_mode not in ("custom", "codex"):
        raise ValueError("instructions_mode must be 'custom' or 'codex'")
    append = agent.instructions_mode == "codex"
    params: dict[str, Any] = {
        "approval_policy": policy,
        "hooks": _hook_config(agent.hooks),
        "guardian": agent.guardian,
        "subagents": agent.subagents,
        "model": agent.model,
        "base_instructions": None if append else agent.instructions,
        "instructions": (agent.instructions or None) if append else None,
        "reasoning_effort": agent.reasoning.effort if agent.reasoning else None,
        "reasoning_summary": agent.reasoning.summary if agent.reasoning else None,
        "dynamic_tools": [
            {
                "type": "function",
                "name": f.name,
                "description": f.description,
                "inputSchema": f.parameters if python else _model_parameters(f),
                "deferLoading": f.defer_loading,
            }
            for f in functions.values()
        ],
        "web_search": web_search,
        "state": state,
    }
    mcp_results = [f.name for f in functions.values() if isinstance(f, _MCPResultTool)]
    if mcp_results:
        params["mcp_result_tools"] = mcp_results
    if isinstance(environment, LocalEnvironment):
        params["workspace"] = str(Path(environment.workspace_directory).resolve())
    elif isinstance(environment, Sandbox):
        params["sandbox"] = environment._params()
    elif environment is not None:
        raise TypeError("Expected a LocalEnvironment, Sandbox or None")
    return params, functions


async def _receive(native: _NativeEngine) -> dict[str, Any]:
    try:
        reply = json.loads(await native.receive())
    except (RuntimeError, ValueError) as exc:
        raise EngineError("Cannot read from the Codex engine") from exc
    if not isinstance(reply, dict):
        raise EngineError("Expected a JSON object from engine")
    return reply


def _write(native: _NativeEngine, message: dict[str, Any]) -> None:
    try:
        native.send(json.dumps(message, allow_nan=False))
    except (RuntimeError, TypeError, ValueError) as exc:
        raise EngineError("Cannot send to the Codex engine") from exc


async def _call_function(
    tool: FunctionTool,
    arguments: dict[str, Any],
    call_id: str,
    *,
    check: Callable[[], None] | None = None,
    recover_argument_errors: bool = False,
) -> dict[str, Any]:
    handler = tool._handler_for_call(check, recover_argument_errors=recover_argument_errors)
    try:
        output: str | Awaitable[str]
        output = handler(arguments)
        if inspect.isawaitable(output):
            output = await output
        if not isinstance(output, str):
            raise TypeError("Handler must return text")
    except _InvalidToolArguments:
        return {
            "success": False,
            "invalidArguments": True,
            "contentItems": [
                {
                    "type": "inputText",
                    "text": (
                        f"Invalid tool arguments for {tool.name}. The tool did not run. "
                        "Check the parameter types and constraints, then try again."
                    ),
                }
            ],
        }
    except Exception as error:
        raise ToolError(
            f"Function tool {tool.name!r} failed: {error}", tool_name=tool.name, call_id=call_id
        ) from error
    return {"success": True, "contentItems": [{"type": "inputText", "text": output}]}
