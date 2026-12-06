"""In-process implementation of the existing session/callback wire protocol."""

from __future__ import annotations

import asyncio
import hashlib
import json
from copy import deepcopy
from dataclasses import asdict
from typing import Any, cast
from uuid import uuid4

from openai.types.responses import ResponseInputItemParam

from openai_agents.classic.exceptions import ModelBehaviorError, ModelTimeoutError
from openai_agents.classic.items import ModelResponse
from openai_agents.classic.models._response_terminal import _IncompleteResponse
from openai_agents.classic.models._retry_runtime import get_status_code
from openai_agents.classic.models.interface import Model
from openai_agents.classic.run_config import DEFAULT_MAX_TURNS
from openai_agents.classic.run_internal.items import drop_orphan_function_calls
from openai_agents.codex._python_history import (
    _check_history,
    _check_model_item,
    _fields,
    _id,
    _invalid,
    _json_payload,
    _model_item,
)
from openai_agents.codex._python_model import _generate, _prepare, _tool_specs, _UnsupportedSettings
from openai_agents.codex.errors import RunError
from openai_agents.codex.provider import ClassicProvider
from openai_agents.codex.usage import TokenUsage


def _validate_counts(tokens: TokenUsage) -> None:
    if any(type(value) is not int or value < 0 for value in asdict(tokens).values()):
        raise _invalid()


def _detail(value: int | None) -> int:
    return 0 if value is None else value


def _counts(response: ModelResponse) -> TokenUsage | None:
    usage = response.usage
    tokens = TokenUsage(
        input_tokens=usage.input_tokens,
        cached_input_tokens=_detail(usage.input_tokens_details.cached_tokens),
        cache_write_input_tokens=_detail(
            getattr(usage.input_tokens_details, "cache_write_tokens", None)
        ),
        output_tokens=usage.output_tokens,
        reasoning_output_tokens=_detail(usage.output_tokens_details.reasoning_tokens),
        total_tokens=usage.total_tokens,
    )
    _validate_counts(tokens)
    return tokens if tokens.total_tokens else None


def _consumed(call_id: str) -> str:
    return hashlib.sha256(call_id.encode()).hexdigest()


class _PythonEngine:
    """Keep provider calls separate from the SDK's existing tool authorization."""

    def __init__(self, provider: ClassicProvider) -> None:
        self._provider = provider
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._waiting: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._started_call = False
        self._models: dict[str, Model] = {}
        self._state: dict[str, Any] = {}
        self._params: dict[str, Any] = {}
        self._interrupted = False

    def _emit(self, data: dict[str, Any]) -> None:
        self._queue.put_nowait(_json_payload(data))

    def _event(self, method: str, **params: Any) -> None:
        self._emit({"method": method, "params": params})

    def _error(
        self, key: int, code: str, fields: tuple[str, ...] = (), status: int | None = None
    ) -> None:
        details: dict[str, Any] = {"unsupported_settings": fields} if fields else {}
        if status is not None:
            details["http_status_code"] = status
        try:
            self._emit(
                {
                    "id": key,
                    "error": {
                        "message": "Python model turn failed (" + code + ")",
                        "data": {code: details},
                    },
                }
            )
        except RunError:
            # Even malformed provider error metadata must leave a terminal reply for the reader.
            self._emit(
                {
                    "id": key,
                    "error": {
                        "message": "Python model turn failed (model_error)",
                        "data": {"model_error": {}},
                    },
                }
            )

    def send(self, message: str) -> None:
        data = json.loads(message)
        method = data.get("method")
        if method == "interrupt":
            self._interrupted = True
            # A task cancelled before its first step cannot acknowledge the interrupt.
            if self._running and self._task is not None:
                self._task.cancel()
            return
        key = data["id"]
        if method is None:
            future = self._waiting.get(key)
            if future is not None and not future.done():
                future.set_result(data["result"])
            return
        params = data["params"]
        if method == "open":
            self._params = params
            self._state = deepcopy(params.get("state")) or {
                "version": 4,
                "python_model": 1,
                "thread_id": str(uuid4()),
                "items": [],
            }
            result = {"thread_id": self._state["thread_id"]}
        elif method == "prepare":
            result = self._state
        elif method == "run":
            self._interrupted = False
            self._started_call = False
            self._task = asyncio.create_task(self._run(key, params))
            return
        elif method == "close":
            result = {}
        else:
            self._error(key, "invalid_input")
            return
        self._emit({"id": key, "result": result})

    async def receive(self) -> str:
        return await self._queue.get()

    def checkpoint_after_call(self) -> dict[str, Any] | None:
        """Return only settled turn state after a callback may have run."""
        if not self._started_call or self._running:
            return None
        return deepcopy(self._state)

    async def close(self) -> None:
        self._interrupted = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self._models.clear()

    def _process(
        self,
        response: ModelResponse,
        names: set[str],
        seen: set[str],
        choice: object,
        parallel: bool | None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        items = []
        calls = 0
        final = None
        retired: set[str] = set(self._state.get("retired_calls", ()))
        for raw in response.output:
            item = _model_item(raw)
            _check_model_item(item)
            if item["type"] == "function_call":
                key, name = item["call_id"], item["name"]
                if (
                    item.get("namespace") is not None
                    or name not in names
                    or key in seen
                    or _consumed(key) in retired
                    or calls >= 128
                    or choice == "none"
                    or choice not in (None, "auto", "required", name)
                    or (parallel is False and calls)
                ):
                    raise _invalid()
                seen.add(key)
                calls += 1
            elif item["type"] == "message" and item.get("phase") != "commentary":
                final = "".join(part["text"] for part in item["content"])
            items.append(item)
        if choice not in (None, "auto", "none") and not calls:
            raise _invalid()
        return items, final

    def _publish(self, item: dict[str, Any]) -> None:
        if item.get("role") == "assistant":
            item = {
                "type": "agentMessage",
                "id": item.get("id"),
                "text": "".join(part["text"] for part in item["content"]),
                "phase": item.get("phase"),
            }
        elif item["type"] == "reasoning":
            item = {
                "type": "reasoning",
                "id": item.get("id"),
                "summary": [part["text"] for part in item.get("summary", ())],
            }
        self._event("item/completed", item=item)

    def _check_active(self) -> None:
        if self._interrupted:
            raise asyncio.CancelledError

    def _delta(self, item_id: str, delta: str) -> None:
        self._check_active()
        _id(item_id)
        if not isinstance(delta, str):
            raise _invalid()
        self._event("item/agentMessage/delta", itemId=item_id, delta=delta)

    async def _run(self, key: int, params: dict[str, Any]) -> None:
        turn = str(uuid4())
        result: dict[str, Any] = {
            "turn_id": turn,
            "state": self._state,
            "model_context_window": None,
            "final_output": None,
            "timing": {},
        }
        failure = None
        status = None
        fields: tuple[str, ...] = ()
        try:
            self._running = True
            self._event("turn/started", turn_id=turn)
            self._check_active()
            await self._steps(params, result)
        except asyncio.CancelledError:
            if self._interrupted:
                result["interrupted"] = True
            else:
                failure = "turn_aborted"
        except Exception as error:
            # Original provider exceptions and their private chains stay inside this task.
            known = {
                "unsupported_model",
                "unsupported_storage",
                "unsupported_input",
                "invalid_input",
                "invalid_response",
                "incomplete_response",
                "model_refused",
                "turn_aborted",
            }
            status = get_status_code(error)
            if isinstance(error, (TimeoutError, asyncio.TimeoutError, ModelTimeoutError)):
                failure = "model_timeout"
            elif isinstance(error, _IncompleteResponse):
                failure = "incomplete_response"
            elif isinstance(error, ModelBehaviorError):
                failure = "invalid_response"
            elif isinstance(error, RunError) and error.code in known:
                failure = error.code
            elif status == 429:
                failure = "rate_limit_exceeded"
            elif status == 503:
                failure = "server_overloaded"
            else:
                failure = "model_error"
            fields = error.fields if type(error) is _UnsupportedSettings else ()
        finally:
            self._running = False
            self._waiting.clear()
        if failure is not None:
            self._error(key, failure, fields, status)
        else:
            result["thread_usage"] = self._state.get("usage")
            try:
                self._emit({"id": key, "result": result})
            except RunError:
                self._error(key, "invalid_response")

    async def _steps(self, params: dict[str, Any], result: dict[str, Any]) -> None:
        grant = self._provider._select(self._params["model"])
        source = self._provider.model_provider
        if grant.name not in self._models:
            self._models[grant.name] = source.get_model(grant.name)
        model = self._models[grant.name]
        if not isinstance(model, Model):
            raise RunError("Resolver must return a Model", code="unsupported_model")
        history = self._state["items"]
        history.append(
            {"role": "user", "content": [{"type": "input_text", "text": params["text"]}]}
        )
        seen = {item["call_id"] for item in history if item.get("type") == "function_call"}
        specs = self._params["dynamic_tools"]
        tools = _tool_specs(specs)
        result["model_context_window"] = grant.context_window
        step = 0
        while True:
            self._check_active()
            if step >= DEFAULT_MAX_TURNS:
                raise RunError("Classic model turn exceeded its step limit", code="turn_aborted")
            step += 1
            settings = _prepare(self._provider, model, grant, self._params, step)
            names = {spec["name"] for spec in specs}
            # A provider may normalize its settings in place. Keep the caller's
            # dispatch constraints across the model await.
            choice, parallel = settings.tool_choice, settings.parallel_tool_calls
            if choice not in (None, "auto", "none", "required", *names) or (
                choice == "required" and not names
            ):
                raise RunError("Tool choice requires a declared function", code="unsupported_model")
            response = await _generate(
                self._provider,
                model,
                settings,
                self._params.get("base_instructions"),
                history,
                tools,
                self._delta,
            )
            # A provider can swallow cancellation and still return a tool call or answer.
            self._check_active()
            items, answer = self._process(response, names, seen, choice, parallel)
            counts = _counts(response)
            self._event(
                "response/completed",
                response_id=_id(response.response_id)
                if response.response_id is not None
                else uuid4().hex,
                token_usage=asdict(counts) if counts else None,
            )
            if counts is not None:
                previous = self._state.get("usage")
                self._state["usage"] = {
                    name: count + (previous or {}).get(name, 0)
                    for name, count in asdict(counts).items()
                }
            outputs = []
            try:
                for item in items:
                    self._publish(item)
                    if item["type"] != "function_call":
                        continue
                    call_id = item["call_id"]
                    # A cancelled or uncertain callback must never become a fresh call on resume.
                    retired: set[str] = set(self._state.get("retired_calls", ()))
                    retired.add(_consumed(call_id))
                    self._state["retired_calls"] = sorted(retired)
                    self._started_call = True
                    future = self._waiting[call_id] = asyncio.get_running_loop().create_future()
                    self._emit(
                        {
                            "method": "callback/request",
                            "id": call_id,
                            "params": {
                                "kind": "function_tool",
                                "thread_id": self._state["thread_id"],
                                "turn_id": result["turn_id"],
                                "call_id": call_id,
                                "details": {
                                    "tool": item["name"],
                                    "namespace": None,
                                    "arguments": json.loads(item["arguments"]),
                                },
                            },
                        }
                    )
                    reply = await future
                    parts = reply["contentItems"]
                    if any(part.get("type") != "inputText" for part in parts):
                        raise RunError(
                            "Python route tool output must be text", code="unsupported_input"
                        )
                    output = {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": "".join(part["text"] for part in parts),
                    }
                    outputs.append(output)
                    self._event("tool/item", item=output, success=reply["success"])
            finally:
                # Classic keeps settled pairs and drops the reasoning attached
                # to each unanswered call. Its consumed ID stays retired.
                batch = cast(list[ResponseInputItemParam], [*items, *outputs])
                history.extend(drop_orphan_function_calls(batch))
            if not any(item["type"] == "function_call" for item in items):
                result["final_output"] = answer
                return


def _check_state(state: dict[str, Any]) -> None:
    _fields(
        state,
        "version",
        "python_model",
        "thread_id",
        "items",
        "retired_calls",
        "usage",
        "sdk_settings",
        "session_id",
    )
    if (
        state.get("version") != 4
        or type(state.get("python_model")) is not int
        or state["python_model"] != 1
        or not isinstance(state.get("items"), list)
    ):
        raise _invalid()
    _id(state.get("thread_id"))
    _check_history(state["items"])
    retired = state.get("retired_calls", [])
    if not isinstance(retired, list) or any(
        not isinstance(value, str)
        or len(value) != 64
        or any(char not in "0123456789abcdef" for char in value)
        for value in retired
    ):
        raise _invalid()
    if "usage" in state:
        _validate_counts(TokenUsage(**state["usage"]))
