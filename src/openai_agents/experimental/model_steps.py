"""Experimental Codex support for hosts that record and replay activities.

Register `run_model_step` on a worker as an activity. In the workflow, pass
an async function that schedules that activity to `use_model_steps`. For
example, given a host with a `schedule(name, argument)` function::

    from openai_agents import Agent
    from openai_agents.codex import FunctionTool
    from openai_agents.experimental.model_steps import use_model_steps

    async def answer(model, question, schedule):
        async def generate(request):
            return await schedule("model_step", request)

        async def lookup(arguments):
            return await schedule("lookup", arguments["key"])

        tool = FunctionTool(
            name="lookup",
            description="Look up a key.",
            parameters={
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "required": ["key"],
            },
            handler=lookup,
        )
        with use_model_steps(generate):
            return await Agent(model=model, tools=[tool]).run(question)

Here the worker runs `run_model_step` for `model_step` and a separate
function returning text for `lookup`. On replay the host returns each
recorded outcome. If the worker fails before recording a result, the host
may retry that call. Make tool side effects safe to repeat.

Pin workers and workflows to the same SDK build. The opaque payloads and
state format can change between builds. Keep the old build available for
workflows with recorded histories.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from typing import Any

from openai_agents.codex.agent import Agent, Reasoning, _AgentToolHandler, _model_steps
from openai_agents.codex.engine import Engine, _prepare_session, _receive, _turn_result
from openai_agents.codex.errors import MaxTurnsExceeded, RunError
from openai_agents.codex.events import ItemCompleted, ResponseCompleted, _parse_event
from openai_agents.codex.result import ConversationState, RunResult
from openai_agents.codex.skills import _has_skill_settings
from openai_agents.codex.tool import FunctionTool
from openai_agents.codex.usage import TokenUsage, Usage

from ._step_context import defer_context

__all__ = ["run_model_step", "use_model_steps"]

_Payload = dict[str, Any]
_Execute = Callable[[_Payload], Awaitable[_Payload]]


@contextmanager
def use_model_steps(
    execute: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
) -> Iterator[None]:
    """Dispatch each Codex generation in Agent.run via execute.

    Pass each opaque JSON request to run_model_step and return the matching
    result unchanged. A result can refer to tool outputs in its request.
    The deprecated Codex Runner.run delegates to Agent.run. Streaming and session
    methods bypass this scope. Child tasks inherit it. Await them before exiting.

    Use fresh text turns without an executor, policies or native subagents.
    Calls in one response run concurrently by default. Set `Agent.max_function_tool_concurrency`
    to a positive integer to limit them. Results return in model order before the next step.
    Use a manual async Codex FunctionTool, a plain Classic function tool, or
    Agent.as_tool() with a text-only child. The child cannot delegate again.
    A response can call up to two specialists across all tool names. The
    manager's usage excludes child calls. Set max_turns on each as_tool binding.
    If a strict Classic call omits a required top-level argument, the model
    gets one chance per turn to correct the batch before any callback runs.
    Tool callbacks replay in the calling context. Schedule side effects as
    activities. Protect recorded inputs and outputs as conversation data.
    The workflow retains full records for usage and the final state. A worker
    receives only the prompt history and the pending results for its next step.
    Keep each new batch and the retained prompt within the host's payload limit.
    The returned state omits a reproducible part of the native context.
    Open agent.session(state=result.state) outside the workflow to get a full
    snapshot without another model request. Use the same settings and matching
    Codex function tools. Resume fails if the context cannot be reproduced.
    Use only trusted records from the same build and worker configuration.
    """
    run = partial(_run, execute)
    token = _model_steps.set(run)
    try:
        yield
    finally:
        # A workflow task discarded by the host may be finalized in another context.
        if _model_steps.get() is run:
            _model_steps.reset(token)


async def run_model_step(request: dict[str, Any]) -> dict[str, Any]:
    """Execute one model step in a worker. Return an opaque JSON result.

    Only pass requests produced by use_model_steps. Each request opens a fresh
    engine and either starts the turn or loads the model input and latest results.
    Only the calling workflow assembles cumulative usage and resumable state.
    No tool callback executes in this operation. Retries may repeat inference.
    A RunError with code "unsupported_step" indicates an unsupported response.
    Do not retry that failure or a ValueError from an invalid request.
    """
    try:
        params = _params(request["settings"])
        step = request["input"]
        if step["kind"] not in ("start", "resume"):
            raise ValueError("Expected a model generation")
        history = request.get("history")
        if history is not None:
            history = _restore_input(history, step["turn_id"])
        required = {
            t["name"]: t["inputSchema"].get("required", ())
            for t in params["dynamic_tools"]
            if t.get("strict")
        }
        data = {"agent": params, "input": step, "history": history, "strict_tools": list(required)}
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Invalid model step request") from exc
    events: list[_Payload] = []
    async with Engine() as engine:
        native = engine._start_request("model_step", data)
        while True:
            reply = await _receive(native)
            if "method" not in reply:
                result: _Payload = engine._result(reply)
                # Record this decision with the generation. Replaying older results
                # must never skip a callback that scheduled a recorded activity.
                if any(
                    key not in call["arguments"]
                    for call in result.get("calls", ())
                    for key in required.get(call["name"], ())
                ):
                    result["missing_arguments"] = True
                if history is not None and "state" in result:
                    _split_state(result, history)
                if "state" in result:
                    try:
                        if required:
                            # Only the sampling worker uses extension tools. Restoring
                            # this state uses the caller's regular Codex functions.
                            result["state"]["items"][0]["payload"]["dynamic_tools"] = [
                                {k: v for k, v in tool.items() if k != "strict"}
                                for tool in params["dynamic_tools"]
                            ]
                        defer_context(result["state"])
                    except (KeyError, TypeError, ValueError, IndexError) as exc:
                        # Retrying a completed generation cannot fix the context format.
                        raise RunError(
                            "Unsupported native context", code="unsupported_step"
                        ) from exc
                _share_records(result, events)
                result["events"] = events
                _pack_records(result, step.get("outputs", []))
                return result
            events.append(reply)


# Only response items, their ordering and the output limit affect the next
# request. Keep original native records in the workflow for the final state.
_ORDER = (
    "history_sequence",
    "sampled_through_sequence",
    "user_input_order",
    "fallback_token_limit_override",
)


# Store common shapes as arrays. Preserve every provider-visible field and
# leave messages, reasoning items and unfamiliar shapes as ordinary objects.
_CHAT = "internal_chat_message_metadata_passthrough"
_TOOL_FIELDS = {
    "function_call": ("call_id", "name", "arguments", "id"),
    "function_call_output": ("call_id", "output", "id"),
}


def _model_item(row: _Payload, turn: str, prompt_outputs: _Payload | None = None) -> list[Any]:
    item = row["payload"]
    meta = row.get("metadata", {})
    kind = item["type"]
    if kind == "function_call_output" and prompt_outputs and item["call_id"] in prompt_outputs:
        text, limit = prompt_outputs[item["call_id"]]
        item = {**item, "output": text}
        meta = {**meta, "fallback_token_limit_override": limit}
    fields = _TOOL_FIELDS.get(kind)
    if fields and item.keys() == {"type", *fields, _CHAT} and isinstance(item[_CHAT], dict):
        chat = item[_CHAT]
        if chat == {"turn_id": turn}:
            chat = None
        elif chat.keys() == {"turn_id", "create_time"}:
            chat = [chat["turn_id"], chat["create_time"]]
        item = [kind.removeprefix("function_"), [item[k] for k in fields], chat]
    return [item, *(meta.get(key) for key in _ORDER)]


def _restore_item(packed: list[Any], turn: str) -> _Payload:
    body, *position = packed
    if isinstance(body, list):
        tag, values, chat = body
        kind = f"function_{tag}"
        if chat is None:
            chat = {"turn_id": turn}
        elif isinstance(chat, list):
            turn_id, created = chat
            chat = {"create_time": created, "turn_id": turn_id}
        body = {"type": kind, **dict(zip(_TOOL_FIELDS[kind], values, strict=True)), _CHAT: chat}
    elif body["type"] == "reasoning" and "content" not in body:
        # Native history omits empty reasoning content, then writes null on resume.
        # Match that representation without changing the workflow's original record.
        body = {**body, "content": None}
    meta = {k: v for k, v in zip(_ORDER, position, strict=True) if v is not None}
    meta["client_authored"] = False
    return {"type": "response_item", "payload": body, "metadata": meta}


def _restore_input(history: _Payload, turn: str) -> _Payload:
    start = {"type": "task_started", "turn_id": turn, "root_turn_id": turn}
    items: list[_Payload] = [{"type": "event_msg", "payload": start}]
    items.extend(_restore_item(packed, turn) for packed in history["items"])
    return {**history, "items": items}


def _split_state(result: _Payload, history: _Payload) -> None:
    # The native reader places the turn start before the worker's context,
    # then copies the input items. Return only the new context and suffix.
    state = result["state"]
    rows = state["items"]
    first = next((i + 1 for i, row in enumerate(rows) if row["type"] == "turn_context"), 0)
    end = first + len(history["items"]) - 1
    if (
        not first
        or rows[first:end] != history["items"][1:]
        or rows[1]["payload"].get("type") != "task_started"
    ):
        raise RunError("Native resume changed the input prefix", code="unsupported_step")
    state["items"] = rows[:first]
    result["tail"] = rows[end:]


def _share_records(result: _Payload, events: list[_Payload]) -> None:
    # Link identical public tool events to the native record in this same
    # activity result. Keep unmatched events intact, including their order.
    rows = result["history"]["items"] if "history" in result else result.get("tail", [])
    tools: dict[tuple[str, str], int] = {}
    for index, row in enumerate(rows):
        item = row["payload"]
        if row["type"] == "token_usage_record":
            # The workflow recomputes both totals from the reported deltas.
            del item["turn_token_usage"], item["thread_token_usage"]
        elif row["type"] == "response_item" and "call_id" in item:
            tools[item["type"], item["call_id"]] = index
    for event in events:
        if event["method"] == "tool/item":
            item = event["params"]["item"]
            match_index = tools.get((item["type"], item["call_id"]))
            if match_index is not None and rows[match_index]["payload"] == item:
                event["params"]["item"] = match_index


# Fixed order for the experimental wire format. Keep unrecognized fields literal.
_COUNTERS = (
    "cache_write_input_tokens",
    "cached_input_tokens",
    "input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)


def _read_event(event: Any) -> _Payload:
    if isinstance(event, dict):
        return event
    kind, key, value = event
    if kind == "tool":
        return {"method": "tool/item", "params": {"item": key, "success": value}}
    if kind == "usage":
        counts = dict(zip(_COUNTERS, value, strict=True))
        return {
            "method": "response/completed",
            "params": {"response_id": key, "token_usage": counts},
        }
    raise ValueError("Unknown step event")


def _pack_event(event: _Payload) -> _Payload | list[Any]:
    params = event["params"]
    if event["method"] == "tool/item" and type(params["item"]) is int:
        packed = ["tool", params["item"], params.get("success")]
    elif event["method"] == "response/completed" and params.get("token_usage") is not None:
        counts = params["token_usage"]
        if "response_id" not in params or counts.keys() != set(_COUNTERS):
            return event
        packed = ["usage", params["response_id"], [counts[k] for k in _COUNTERS]]
    else:
        return event
    return packed if json.dumps(_read_event(packed)) == json.dumps(event) else event


def _read_record(row: Any, reply: _Payload, outputs: dict[str, str]) -> _Payload:
    if isinstance(row, dict):
        return row
    turn = reply["turn_id"]
    if type(row) is int:
        # Index of the exact public completion in this activity result.
        event = reply["events"][row]
        if row < 0 or event["method"] != "response/completed":
            raise ValueError("Expected a completion")
        thread = reply["history" if "history" in reply else "state"]["thread_id"]
        params = event["params"]
        counts = params["token_usage"]
        usage = {
            "response_id": params["response_id"],
            "root_turn_id": turn,
            "session_id": thread,
            "thread_id": thread,
            "turn_id": turn,
            "usage": counts,
        }
        if "state" in reply and "tail" not in reply:
            usage.update(turn_token_usage=counts.copy(), thread_token_usage=counts.copy())
        return {"payload": dict(sorted(usage.items())), "type": "token_usage_record"}

    # Reuse the input encoding, including the original item ID and ordering.
    packed, attributed = row
    restored = _restore_item(packed, turn)
    item, meta = restored["payload"], restored["metadata"]
    if item["type"] == "function_call_output":
        item["output"] = outputs[item["call_id"]]
    # Older workers used a boolean for two metadata fields that Codex 0.173 removed.
    if attributed is not None:
        meta["model_search_state"] = "unused"
        if attributed:
            meta["mcp_attribution"] = {"status": "none"}
    return {
        "metadata": dict(sorted(meta.items())),
        "payload": dict(sorted(item.items())),
        "type": "response_item",
    }


def _pack_records(reply: _Payload, pending: list[_Payload]) -> None:
    outputs = {item["call_id"]: item["output"] for item in pending}
    key = "history" if "history" in reply else "state"
    rows = reply["tail"] if "tail" in reply else reply[key]["items"]
    completion = next(
        (
            i
            for i, e in enumerate(reply["events"])
            if e["method"] == "response/completed"
            and "response_id" in e["params"]
            and e["params"].get("token_usage") is not None
        ),
        None,
    )
    for i, row in enumerate(rows):
        item = row["payload"]
        candidate: int | list[Any]
        if row["type"] == "token_usage_record" and completion is not None:
            candidate = completion
        elif row["type"] == "response_item" and item["type"] in _TOOL_FIELDS:
            packed = _model_item(row, reply["turn_id"])
            if not isinstance(packed[0], list):
                continue
            if item["type"] == "function_call_output":
                if item["call_id"] not in outputs or outputs[item["call_id"]] != item["output"]:
                    continue
                packed[0][1][1] = None
            candidate = [packed, None]
        else:
            continue
        # Require the complete row, including scalar types, optional metadata
        # and field order. Unfamiliar or transformed records stay literal.
        if json.dumps(_read_record(candidate, reply, outputs)) == json.dumps(row):
            rows[i] = candidate
    reply["events"] = [_pack_event(e) for e in reply["events"]]


def _read_records(reply: _Payload, pending: list[_Payload]) -> _Payload:
    outputs = {item["call_id"]: item["output"] for item in pending}
    key = "history" if "history" in reply else "state"
    rows = reply["tail"] if "tail" in reply else reply[key]["items"]
    try:
        reply = {**reply, "events": [_read_event(event) for event in reply["events"]]}
        restored = [_read_record(row, reply, outputs) for row in rows]
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        raise RunError("Invalid model result reference", code="invalid_step") from exc
    if "tail" in reply:
        return {**reply, "tail": restored}
    return {**reply, key: {**reply[key], "items": restored}}


def _events(reply: _Payload) -> Iterator[_Payload]:
    for event in reply["events"]:
        if event["method"] == "tool/item" and isinstance(event["params"]["item"], int):
            rows = reply["history"]["items"] if "history" in reply else reply["tail"]
            params = event["params"]
            item = deepcopy(rows[params["item"]]["payload"])
            yield {**event, "params": {**params, "item": item}}
        else:
            yield event


def _assemble(
    final: _Payload, records: list[_Payload]
) -> tuple[ConversationState, _Payload | None]:
    # For a fresh turn on a single thread, both totals come from the same deltas.
    state = final["state"]
    if not records:
        return ConversationState(state), final["thread_usage"]
    rows = [*records, *final["tail"]]
    counts: _Payload | None = None
    for index, row in enumerate(rows):
        item = row["payload"]
        if row["type"] == "token_usage_record":
            counts = {k: (counts or {}).get(k, 0) + v for k, v in item["usage"].items()}
            item = {**item, "turn_token_usage": counts, "thread_token_usage": counts}
        elif (
            row["type"] == "event_msg"
            and item["type"] == "token_count"
            and item.get("info")
            and counts is not None
        ):
            item = {**item, "info": {**item["info"], "total_token_usage": counts}}
        else:
            continue
        rows[index] = {**row, "payload": item}
    return ConversationState({**state, "items": rows}), counts


_Invoke = Callable[[str, _Payload], Awaitable[Any]]


@dataclass(kw_only=True)
class _StepTool(FunctionTool):
    """A workflow-only tool that forwards the original call ID to another invoker."""

    invoke: _Invoke
    is_catalog_browse: bool = False


def _tool(tool: object, *, allow_delegation: bool = True) -> tuple[_Payload, _Invoke]:
    if type(tool) is FunctionTool or type(tool) is _StepTool:
        if tool.defer_loading:
            raise ValueError("Model steps do not support defer_loading")
        if tool.needs_approval or tool._mcp_review(False) is not None or tool._has_policy:
            raise ValueError("Expected a manual async function tool without policies")
        spec = {
            "name": tool.name,
            "description": tool.description,
            "type": "function",
            "inputSchema": tool.parameters,
        }
        if type(tool) is _StepTool:
            return {**spec, "strict": True}, tool.invoke
        handler = tool.handler
        if type(handler) is _AgentToolHandler:
            if not allow_delegation:
                raise ValueError("Model step children cannot delegate to other agents")
            child = handler.model_step_agent
            if child is None:
                raise ValueError("Model step agent tools cannot use executors or custom extractors")
            child_settings, _ = _settings(child, allow_delegation=False)
            _params(child_settings)
            # The SDK's async binding retains the original argument validator.
            handler = handler.default
        # A decorated synchronous tool may offload work to an executor during replay.
        if (
            not inspect.iscoroutinefunction(handler)
            or getattr(handler, "_invoke_with_check", None) is not None
        ):
            raise ValueError("Expected a manual async function tool without policies")

        async def invoke_native(_call_id: str, arguments: _Payload) -> Any:
            return await handler(arguments)

        return spec, invoke_native

    # Existing integrations use Classic function tools to schedule their own activities.
    from openai_agents.classic import FunctionTool as ClassicTool
    from openai_agents.classic.tool import (
        ToolOriginType,
        get_function_tool_origin,
        get_function_tool_responses_only_features,
    )
    from openai_agents.classic.tool_context import ToolContext

    if type(tool) is not ClassicTool:
        raise ValueError("Expected a plain function tool")
    origin = get_function_tool_origin(tool)
    if (
        tool.is_enabled is not True
        or tool.needs_approval is not False
        or tool.tool_input_guardrails
        or tool.tool_output_guardrails
        or tool.timeout_seconds is not None
        or tool.custom_data_extractor is not None
        or get_function_tool_responses_only_features(tool)
        or (origin is not None and origin.type != ToolOriginType.FUNCTION)
    ):
        raise ValueError("Unsupported Classic tool policy or extension")
    callback, name = tool.on_invoke_tool, tool.name

    async def invoke_classic(call_id: str, arguments: _Payload) -> Any:
        raw = json.dumps(arguments, allow_nan=False)
        context: ToolContext[Any] = ToolContext(
            context=None, tool_name=name, tool_call_id=call_id, tool_arguments=raw
        )
        return await callback(context, raw)

    return {
        "name": name,
        "description": tool.description,
        "type": "function",
        "inputSchema": tool.params_json_schema,
        "strict": tool.strict_json_schema,
    }, invoke_classic


def _settings(agent: Agent, *, allow_delegation: bool = True) -> tuple[_Payload, _Invokers]:
    if agent.provider is not None:
        raise ValueError("Model steps do not support agent provider overrides")
    if agent.output_type is not None:
        raise ValueError("Model steps cannot set an output type")
    if agent.load_user_instructions or agent.load_config:
        raise ValueError("Model steps cannot load personal files")
    if (
        type(agent) is not Agent
        or agent.subagents not in (False, None)
        or agent.subagent_roles
        or agent.hooks
        or agent.handoffs
        or agent.guardian
        or agent.approval_handler is not None
        or agent.approval_policy not in (None, "never")
    ):
        raise ValueError("Unsupported agent policy, hook or subagent")
    if _has_skill_settings(agent):
        raise ValueError("Model steps do not support skill settings")
    if agent.auto_compact_token_limit is not None:
        raise ValueError("Model steps do not support auto_compact_token_limit")
    invokers = {}
    specialists: set[str] = set()
    browsers: set[str] = set()
    tools = []
    for tool in agent.tools:
        spec, invoke = _tool(tool, allow_delegation=allow_delegation)
        name = spec["name"]
        if not name or name in invokers:
            raise ValueError("Empty or duplicate workflow tool name")
        invokers[name] = invoke
        if type(tool) is FunctionTool and type(tool.handler) is _AgentToolHandler:
            specialists.add(name)
        if type(tool) is _StepTool and tool.is_catalog_browse:
            browsers.add(name)
        tools.append(spec)
    settings: _Payload = {
        "model": agent.model,
        "instructions": agent.instructions,
        "instructions_mode": agent.instructions_mode,
        "effort": agent.reasoning.effort if agent.reasoning else None,
        "summary": agent.reasoning.summary if agent.reasoning else None,
        "tools": tools,
    }
    # Keep replay payloads unchanged when no cache policy was requested.
    if agent.prompt_cache_key is not None:
        settings["prompt_cache_key"] = agent.prompt_cache_key
    if agent.prompt_cache_ttl is not None:
        settings["prompt_cache_ttl"] = agent.prompt_cache_ttl
    return settings, _Invokers(invokers, agent._function_limit(default=None), specialists, browsers)


def _params(settings: _Payload) -> _Payload:
    # Reconstruct only the permitted settings on the activity worker.
    if set(settings) - {"prompt_cache_key", "prompt_cache_ttl"} != {
        "model",
        "instructions",
        "instructions_mode",
        "effort",
        "summary",
        "tools",
    }:
        raise ValueError("Unexpected agent settings")
    if not isinstance(settings["model"], str) or not settings["model"].strip():
        raise ValueError("Expected a model ID")
    for key in ("instructions", "effort", "summary"):
        if settings[key] is not None and not isinstance(settings[key], str):
            raise ValueError("Invalid Codex agent settings")
    agent = Agent(
        model=settings["model"],
        instructions=settings["instructions"],
        instructions_mode=settings["instructions_mode"],
        prompt_cache_key=settings.get("prompt_cache_key"),
        prompt_cache_ttl=settings.get("prompt_cache_ttl"),
        reasoning=Reasoning(effort=settings["effort"], summary=settings["summary"]),
        subagents=False,
    )
    params, _ = _prepare_session(agent, None, None)
    # These schemas describe the model's choices. No activity target or code crosses the wire.
    for spec in settings["tools"]:
        if (
            not isinstance(spec, dict)
            or set(spec) - {"strict"} != {"type", "name", "description", "inputSchema"}
            or not isinstance(spec.get("strict", False), bool)
            or spec["type"] != "function"
            or not isinstance(spec["name"], str)
            or not isinstance(spec["description"], str)
            or not isinstance(spec["inputSchema"], dict)
        ):
            raise ValueError("Invalid workflow tool schema")
    params["dynamic_tools"] = settings["tools"]
    return params


@dataclass(frozen=True)
class _Invokers:
    """Keep local scheduling choices and functions out of the worker payload."""

    functions: dict[str, _Invoke]
    limit: int | None
    specialists: set[str]
    browsers: set[str]


async def _invoke_batch(calls: list[_Payload], invokers: _Invokers) -> list[_Payload]:
    # Check the whole batch before starting any workflow callbacks.
    if not calls or any(call["name"] not in invokers.functions for call in calls):
        raise RunError("Unexpected workflow tool", code="invalid_step")
    if invokers.specialists and sum(call["name"] in invokers.specialists for call in calls) > 2:
        raise RunError("At most two specialist calls per response", code="invalid_step")
    if invokers.browsers and sum(call["name"] in invokers.browsers for call in calls) > 1:
        raise RunError("At most one catalog query per response", code="invalid_step")

    async def invoke(call: _Payload) -> _Payload:
        try:
            output = await invokers.functions[call["name"]](call["call_id"], call["arguments"])
        except (TypeError, ValueError) as exc:
            raise RunError("Invalid workflow tool invocation", code="invalid_step") from exc
        if not isinstance(output, str):
            raise RunError("Expected a text tool result", code="invalid_step")
        return {"call_id": call["call_id"], "output": output}

    if len(calls) == 1:
        return [await invoke(calls[0])]
    slots = asyncio.Semaphore(invokers.limit) if invokers.limit is not None else None
    failed = False

    async def dispatch(call: _Payload) -> _Payload:
        nonlocal failed
        if slots is None:
            return await invoke(call)
        async with slots:
            if failed:
                raise asyncio.CancelledError
            try:
                return await invoke(call)
            except (Exception, asyncio.CancelledError):
                failed = True
                raise

    tasks = [asyncio.create_task(dispatch(call)) for call in calls]
    try:
        # gather preserves model order even when activities finish in reverse.
        return list(await asyncio.gather(*tasks))
    except (Exception, asyncio.CancelledError):
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _run(execute: _Execute, agent: Agent, prompt: str, max_turns: int | None) -> RunResult:
    try:
        settings, invokers = _settings(agent)
        _params(settings)
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Expected a nonempty text prompt")
    except (ValueError, TypeError) as exc:
        raise RunError(str(exc), code="invalid_step") from exc
    final = await execute({"settings": settings, "input": {"kind": "start", "text": prompt}})
    final = _read_records(final, [])
    turn_id = final["turn_id"]
    events = list(_events(final))
    records: list[_Payload] = []
    prompt_items: list[list[Any]] = []
    seen: set[str] = set()
    corrected = False
    turns = 1
    while "state" not in final:
        calls = final["calls"]
        for call in calls:
            if call["call_id"] in seen:
                raise RunError("Duplicate function call ID", code="unsupported_step")
            seen.add(call["call_id"])
        if final.get("missing_arguments"):
            # Give the model one chance to replace the entire batch before any
            # callbacks run. A failure inside a callback may have had side effects.
            if corrected:
                raise RunError("Missing required workflow tool arguments", code="invalid_step")
            corrected = True
            outputs = [
                {
                    "call_id": call["call_id"],
                    "output": "No tools ran. Retry the batch with all required arguments.",
                    "success": False,
                }
                for call in calls
            ]
        else:
            outputs = await _invoke_batch(calls, invokers)
        if max_turns is not None and turns >= max_turns:
            break
        turns += 1
        history = final["history"]
        batch = history["items"]
        records.extend(batch)
        prompt_items.extend(
            _model_item(row, turn_id, final.get("prompt_outputs"))
            for row in batch
            if row["type"] == "response_item"
        )
        final = await execute(
            {
                "settings": settings,
                "history": {**history, "items": list(prompt_items)},
                "input": {"kind": "resume", "turn_id": turn_id, "outputs": outputs},
            }
        )
        if final["turn_id"] != turn_id:
            raise RunError("Model step changed the active turn", code="invalid_step")
        final = _read_records(final, outputs)
        events.extend(_events(final))
    items = []
    responses = []
    for raw in events:
        event = _parse_event(raw["method"], raw["params"])
        if isinstance(event, ItemCompleted):
            items.append(event.item)
        elif isinstance(event, ResponseCompleted):
            responses.append(event.response)
    if "state" not in final:
        error = MaxTurnsExceeded()
        error.turn_id = turn_id
        error.new_items = items
        error.usage = Usage(responses=responses)
        raise error
    state, counts = _assemble(final, records)
    usage = Usage(
        responses=responses,
        thread=TokenUsage(**counts) if counts is not None else None,
        model_context_window=final["model_context_window"],
    )
    return _turn_result(final, items, usage, state)
