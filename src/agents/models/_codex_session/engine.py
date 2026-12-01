from __future__ import annotations

import asyncio
import errno
import inspect
import json
import os
import sys
from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing
from copy import deepcopy
from dataclasses import dataclass
from importlib import import_module
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from ...util._asyncio_tasks import _consume_future_exception
from .._codex_sandbox import Sandbox
from .approvals import ApprovalHandler, ApprovalRequest, _approve
from .environment import (
    _DEFAULT_ENVIRONMENT,
    Environment,
    LocalEnvironment,
    _resolve_environment,
)
from .errors import EngineError, RunError, ToolError, _error_info
from .events import (
    ItemCompleted,
    ResponseCompleted,
    RunEvent,
    TurnStarted,
    _drain,
    _parse_event,
    _turn_input,
)
from .hooks import _hook_config
from .items import RunItem
from .result import ConversationState, RunResult
from .store import ConversationStore, _lock_conversation
from .stream import _turn_stream
from .tool import FunctionTool, WebSearchTool
from .usage import ResponseUsage, TokenUsage, Usage

if TYPE_CHECKING:
    from .agent import Agent


class _NativeTransport(Protocol):
    def send(self, line: str) -> None: ...
    def receive_blocking(self) -> str | None: ...
    def request_close(self) -> None: ...
    def wait_closed(self) -> None: ...


class _Transport:
    def __init__(self, native: _NativeTransport) -> None:
        self._native = native
        self.closing = False
        # A pending read must leave the application's default executor free for callbacks.
        self._worker = ThreadPoolExecutor(max_workers=1)
        self._reader = asyncio.Lock()
        self._pending: asyncio.Future[str | None] | None = None

    def send(self, line: str) -> None:
        self._native.send(line)

    async def receive(self) -> str | None:
        async with self._reader:
            if self._pending is None:
                self._pending = asyncio.get_running_loop().run_in_executor(
                    self._worker, self._native.receive_blocking
                )
            # A cancelled waiter leaves the same frame for the next reader.
            try:
                await asyncio.wait((self._pending,))
            except asyncio.CancelledError:
                self._pending.add_done_callback(_consume_future_exception)
                raise
            received, self._pending = self._pending, None
            return received.result()

    def close(self) -> asyncio.Future[None]:
        # Stop admitting callbacks before waking the reader. Buffered events can still drain.
        self.closing = True
        # Wake a blocked read or full output channel before queuing the join behind it.
        self._native.request_close()
        return asyncio.get_running_loop().run_in_executor(self._worker, self._native.wait_closed)

    def release(self) -> None:
        self._worker.shutdown(wait=False)


def _executable() -> str:
    name = "codex-sdk-runtime.exe" if os.name == "nt" else "codex-sdk-runtime"
    return str(files("agents.models") / "_codex_bin" / name)


def codex_version() -> str:
    """Return the version of Codex linked into the installed engine."""
    version: str = import_module("agents.models._codex_native").CODEX_VERSION
    return version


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
        self._writer: _Transport | None = None
        self._request_id: int | None = None
        self.failure: BaseException | None = None
        self._pending: dict[str, asyncio.Task[None]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._tool_locks: dict[str, asyncio.Lock] = {}

    def bind(self, writer: _Transport, request_id: int) -> None:
        self._writer = writer
        self._request_id = request_id
        if self.stopping:
            self._send_interrupt()

    def interrupt(self) -> None:
        if self.stopping:
            return
        self.stopping = True
        for key in list(self._pending):
            self.cancel(key)
        if self._writer is not None:
            self._send_interrupt()

    def _send_interrupt(self) -> None:
        assert self._writer is not None
        # The run reply acknowledges the stop. There is no second reader.
        _write(self._writer, {"method": "interrupt", "params": {"request_id": self._request_id}})

    def cancel(self, key: str) -> None:
        task = self._pending.pop(key, None)
        if task is not None:
            task.cancel()

    async def finish(self) -> None:
        for key in list(self._pending):
            self.cancel(key)
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def _can_respond(self, key: str) -> bool:
        assert self._writer is not None
        return key in self._pending and not self._writer.closing

    def dispatch(self, callbacks: _Callbacks, reply: dict[str, Any]) -> None:
        assert self._writer is not None
        if self.stopping or self._writer.closing:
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
        assert self._writer is not None
        output: bool | dict[str, Any]
        try:
            if request.kind == "function_tool":
                # Keep function invocations ordered within each Codex thread.
                async with self._tool_locks.setdefault(request.thread_id, asyncio.Lock()):
                    if not self._can_respond(key):
                        return
                    output = await self._invoke(key, callbacks, request)
            else:
                if not self._can_respond(key):
                    return
                output = await _approve(callbacks.approve, request)
            if self._can_respond(key):
                _write(self._writer, {"id": key, "result": output})
        except (Exception, asyncio.CancelledError) as error:
            if self._can_respond(key):
                self._pending.pop(key)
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
        if tool.needs_approval:
            approved = await _approve(callbacks.approve, deepcopy(request))
            if not approved or not self._can_respond(key):
                return {
                    "success": False,
                    "contentItems": [{"type": "inputText", "text": "Rejected by application"}],
                }
        return await _call_function(tool, call["arguments"], request.call_id)


class Engine:
    """An in-process Codex engine. Open with `async with Engine()` and run one turn at a time."""

    def __init__(self) -> None:
        self.codex_version: str | None = None
        self._transport: _Transport | None = None
        self._closing: asyncio.Future[None] | None = None
        self._request_id = 0
        self._busy = False

    async def __aenter__(self) -> Engine:
        if self._transport is not None or self._busy:
            raise EngineError("Engine is already open")
        self._busy = True
        try:
            native = import_module("agents.models._codex_native")
            self._transport = _Transport(
                native._Transport(
                    _executable(),
                    os.getenv("OPENAI_API_KEY"),
                    os.getenv("OPENAI_BASE_URL"),
                )
            )
            self.codex_version = await asyncio.wait_for(_initialize(self._transport), timeout=10)
            return self
        except (OSError, asyncio.TimeoutError) as error:
            await self._close()
            raise EngineError(f"Engine startup failed: {error}") from error
        except BaseException:
            await self._close()
            raise
        finally:
            self._busy = False

    async def __aexit__(self, *exc: object) -> None:
        await self._close()

    async def _close(self) -> None:
        transport = self._transport
        if transport is None:
            return
        if self._closing is None:
            self._closing = asyncio.ensure_future(transport.close())
        closing = self._closing
        cancelled = None
        try:
            # The caller may own a conversation lock. Do not leave its scope
            # until Core has stopped, even if the caller is cancelled again.
            while not closing.done():
                try:
                    await asyncio.shield(closing)
                except asyncio.CancelledError as error:
                    cancelled = error
            closing.result()
        except OSError as error:
            raise EngineError(f"Engine shutdown failed: {error}") from error
        finally:
            if closing.done() and not closing.cancelled() and self._closing is closing:
                self._transport = None
                self._closing = None
                transport.release()
        if cancelled is not None:
            raise cancelled

    async def run(
        self,
        agent: Agent,
        input: str | None = None,
        *,
        text: str | None = None,
        environment: Environment = _DEFAULT_ENVIRONMENT,
        workspace: str | os.PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        state: ConversationState | None = None,
        store: ConversationStore | None = None,
        conversation_id: str | None = None,
    ) -> RunResult:
        """Run one turn from an explicit snapshot or a conversation in a store."""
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
            )
        )

    @_turn_stream
    async def stream(
        self,
        agent: Agent,
        input: str | None = None,
        *,
        text: str | None = None,
        environment: Environment = _DEFAULT_ENVIRONMENT,
        workspace: str | os.PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        state: ConversationState | None = None,
        store: ConversationStore | None = None,
        conversation_id: str | None = None,
    ) -> AsyncGenerator[RunEvent, None]:
        """Yield live events followed by a RunResult. Closing early shuts down this engine."""
        text = _turn_input(input, text)
        if self._busy or self._closing is not None:
            raise EngineError("Engine is already busy")
        self._busy = True
        try:
            async with _lock_conversation(store, conversation_id, state) as conversation:
                target = _resolve_environment(environment, workspace, sandbox)
                callbacks = await self._open_session(agent, target, conversation.state)
                try:
                    async with aclosing(self._stream_turn(text, callbacks)) as events:
                        async for event in events:
                            if isinstance(event, RunResult):
                                result = event
                                break
                            yield event
                        else:
                            raise EngineError("Stream ended before the result")
                except asyncio.CancelledError:
                    # A successful run reply can precede the last callback's cleanup.
                    await self._close()
                    raise
                await self._request("close", {})
                conversation.state = result.state
                if conversation_id is not None:
                    result.state["session_id"] = conversation_id
        finally:
            self._busy = False
        yield result

    async def _open_session(
        self,
        agent: Agent,
        environment: Environment,
        state: ConversationState | None,
        *,
        save_settings: bool = False,
    ) -> _Callbacks:
        params, functions = _prepare_session(agent, environment, state)
        self._settings = None
        if save_settings or (state is not None and "sdk_settings" in state):
            from ._settings import settings_for

            self._settings = settings_for(agent, environment, params.get("workspace"))
        callbacks = _Callbacks(functions, agent.approval_handler)
        opened = await self._request("open", params)
        record: dict[str, Any] = state or {}
        self._session_id = record.get("session_id", opened["thread_id"])
        return callbacks

    async def _request(self, method: str, params: dict[str, Any]) -> Any:
        try:
            transport = await self._start_request(method, params)
            return self._result(await _receive(transport))
        except RunError:
            raise
        except BaseException:
            await self._close()
            raise

    async def _start_request(self, method: str, params: dict[str, Any]) -> _Transport:
        transport = self._transport
        if transport is None:
            raise EngineError("Engine is closed. Open it with 'async with Engine()'.")
        self._request_id += 1
        try:
            _write(transport, {"id": self._request_id, "method": method, "params": params})
        except (TypeError, ValueError, OSError) as error:
            raise EngineError(f"Engine exchange failed: {error}") from error
        return transport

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
        finished = False
        try:
            transport = await self._start_request("run", {"text": text})
            if control is None:
                control = _TurnControl()
            control.bind(transport, self._request_id)
            while True:
                if self._transport is not transport:
                    raise EngineError("Engine closed during the turn")
                reply = await _receive(transport)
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

            if control.failure is not None:
                raise control.failure
            data = self._result(reply)
            if self._settings is not None:
                data["state"]["sdk_settings"] = deepcopy(self._settings)
            if self._session_id != data["state"]["thread_id"]:
                data["state"]["session_id"] = self._session_id
            if data.get("interrupted") and control.stopping:
                # An immediate stop can precede the turn/started notification.
                if turn_id is not None and turn_id != data["turn_id"]:
                    raise EngineError("Unexpected interrupted turn")
                turn_id = data["turn_id"]
                raise _Interrupted(ConversationState(data["state"]))
            if turn_id is None or data["turn_id"] != turn_id:
                raise EngineError("Unexpected completed turn")
            counts = data["thread_usage"]
            result = RunResult(
                turn_id=turn_id,
                final_output=data["final_output"],
                new_items=items,
                usage=Usage(
                    responses=responses,
                    thread=TokenUsage(**counts) if counts is not None else None,
                    model_context_window=data["model_context_window"],
                ),
                state=ConversationState(data["state"]),
            )
            finished = True
        except RunError as failure:
            finished = control is None or control.failure is None
            failure.turn_id = turn_id
            failure.new_items = items
            failure.usage = Usage(responses=responses)
            raise
        except (KeyError, TypeError, ValueError, OSError) as error:
            raise EngineError(f"Engine exchange failed: {error}") from error
        finally:
            try:
                if control is not None:
                    await control.finish()
            finally:
                if not finished:
                    await self._close()
        yield result


def _resolved_workspace(path: Path) -> Path | bytes:
    if sys.getfilesystemencoding() in ("utf-8", "ascii"):
        return path.resolve()

    raw = os.fsencode(path)
    if sys.version_info >= (3, 13):
        # realpath keeps bytes throughout the walk starting with Python 3.13.
        return os.path.realpath(raw)

    # Use the same non-strict symlink walk as realpath. Its final abspath calls
    # normpath(bytes), which can change the target by round-tripping the locale.
    join_realpath = getattr(os.path, "_joinrealpath", None)
    if join_realpath is None:
        raise ValueError("Cannot resolve a local workspace safely with this filesystem codec.")
    resolved: bytes
    resolved, _ = join_realpath(b"", raw, False, {})
    if not os.path.isabs(resolved):
        resolved = os.path.join(os.getcwdb(), resolved)
    # Latin-1 is a one-to-one spelling for lexical normalization only.
    result = os.path.normpath(resolved.decode("latin-1")).encode("latin-1")
    try:
        os.stat(result)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise RuntimeError(f"Symlink loop from {os.fsdecode(result)!r}") from error
    return result


def _prepare_session(
    agent: Agent,
    environment: Environment,
    state: ConversationState | None,
) -> tuple[dict[str, Any], dict[str, FunctionTool]]:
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

    policy = agent.approval_policy
    if policy is None:
        policy = "on-request" if agent.guardian or agent.approval_handler is not None else "never"
    if policy not in ("never", "on-request", "untrusted"):
        raise ValueError(f"Unknown approval policy {policy!r}")
    params: dict[str, Any] = {
        "approval_policy": policy,
        "hooks": _hook_config(agent.hooks),
        "guardian": agent.guardian,
        "subagents": agent.subagents,
        "model": agent.model,
        "instructions": agent.instructions,
        "reasoning_effort": agent.reasoning.effort if agent.reasoning else None,
        "reasoning_summary": agent.reasoning.summary if agent.reasoning else None,
        "dynamic_tools": [
            {
                "type": "function",
                "name": f.name,
                "description": f.description,
                "inputSchema": f.parameters,
            }
            for f in functions.values()
        ],
        "web_search": web_search,
        "state": state,
    }
    if isinstance(environment, LocalEnvironment):
        workspace = Path(environment.workspace_directory)
        if os.name == "posix":
            resolved = _resolved_workspace(workspace)
            # Preserve the actual filesystem bytes when Rust decodes the JSON path as UTF-8.
            try:
                params["workspace"] = os.fsencode(resolved).decode("utf-8")
            except UnicodeError:
                raise ValueError("Local workspace path is not valid UTF-8.") from None
        else:
            params["workspace"] = str(workspace.resolve())
    elif isinstance(environment, Sandbox):
        params["sandbox"] = environment._params()
    elif environment is not None:
        raise TypeError("Expected a LocalEnvironment, Sandbox or None")
    return params, functions


async def _initialize(transport: _Transport) -> str:
    _write(transport, {"id": 0, "method": "initialize", "params": {}})
    reply = await _receive(transport)
    data = reply.get("result")
    if (
        reply.get("id") != 0
        or not isinstance(data, dict)
        or data.get("protocol_version") != 8
        or not isinstance(data.get("codex_version"), str)
    ):
        raise EngineError(f"Incompatible engine handshake: {reply!r}")
    version: str = data["codex_version"]
    return version


async def _receive(transport: _Transport) -> dict[str, Any]:
    try:
        line = await transport.receive()
    except OSError as error:
        raise EngineError(f"Engine disconnected: {error}") from error
    if line is None:
        raise EngineError("Engine disconnected")
    try:
        reply = json.loads(line)
    except ValueError as error:
        raise EngineError("Invalid JSON from engine") from error
    if not isinstance(reply, dict):
        raise EngineError("Expected a JSON object from engine")
    return reply


def _write(writer: _Transport, message: dict[str, Any]) -> None:
    writer.send(json.dumps(message, allow_nan=False))


async def _call_function(
    tool: FunctionTool, arguments: dict[str, Any], call_id: str
) -> dict[str, Any]:
    assert tool.handler is not None
    try:
        output = tool.handler(arguments)
        if inspect.isawaitable(output):
            output = await output
        if not isinstance(output, str):
            raise TypeError("Handler must return text")
    except Exception as error:
        raise ToolError(
            f"Function tool {tool.name!r} failed: {error}", tool_name=tool.name, call_id=call_id
        ) from error
    return {"success": True, "contentItems": [{"type": "inputText", "text": output}]}
