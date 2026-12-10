"""Run-local generic children for the Temporal model-step adapter."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from typing import Any, cast

from openai_agents.classic import FunctionTool as ClassicTool
from openai_agents.codex.agent import Agent, _model_steps
from openai_agents.codex.errors import RunError, _validate_max_turns
from openai_agents.codex.result import RunResult
from openai_agents.codex.tool import FunctionTool, Tool

from .model_steps import _params, _settings

_RESERVED = frozenset(("start_agent", "collect_agent"))


async def run_with_subagents(
    manager: Agent,
    prompt: str,
    *,
    child_tools: Sequence[Tool | ClassicTool],
    max_active: int = 2,
    max_children: int = 4,
    child_max_turns: int | None = None,
    max_turns: int | None = None,
) -> RunResult:
    """Run a manager with bounded, fresh-text children in a Temporal workflow.

    The manager gains ``start_agent(input)`` and ``collect_agent(id)`` tools.
    Children use the manager's model, instructions and reasoning, but receive
    only their own prompt and the explicit identity subset in ``child_tools``.
    Each child applies the manager's function tool concurrency limit independently.
    By default, children have no model call limit. Set ``child_max_turns`` to a
    positive integer to cap each child independently of the manager's ``max_turns``.
    They cannot delegate. IDs and completed outcomes belong to this run only.
    Collection returns final text and can be repeated. Child failures surface
    when collected. An uncollected failure does not replace the manager's result.
    Every exit cancels unfinished children and drains their outcomes. Activity
    cancellation cannot undo effects that have already happened.

    The returned result and usage cover only the manager. The application must
    make business activities safe to retry and register them on its worker.
    """
    from temporalio import workflow

    try:
        if not workflow.in_workflow() or _model_steps.get() is None:
            raise ValueError("run_with_subagents requires the Temporal workflow dispatcher")
        for name, limit in (
            ("max_active", max_active),
            ("max_children", max_children),
            ("child_max_turns", child_max_turns),
        ):
            if name == "child_max_turns" and limit is None:
                continue
            if type(limit) is not int or limit < 1:
                raise ValueError(f"{name} must be a positive integer")
        _validate_max_turns(child_max_turns)
        _validate_max_turns(max_turns)
        settings, _ = _settings(manager)
        _params(settings)
        if any(tool["name"] in _RESERVED for tool in settings["tools"]):
            raise ValueError("Manager tools collide with start_agent or collect_agent")
        permitted = list(child_tools)
        if any(not any(tool is approved for approved in manager.tools) for tool in permitted):
            raise ValueError("child_tools must be an explicit subset of the manager's tools")
        child = Agent(
            model=manager.model,
            instructions=manager.instructions,
            instructions_mode=manager.instructions_mode,
            reasoning=replace(manager.reasoning) if manager.reasoning is not None else None,
            max_function_tool_concurrency=manager.max_function_tool_concurrency,
            tools=cast(list[Tool], permitted),
        )
        child_settings, _ = _settings(child, allow_delegation=False)
        _params(child_settings)
    except (ValueError, TypeError) as exc:
        raise RunError(str(exc), code="invalid_step") from exc

    tasks: dict[str, asyncio.Task[str]] = {}

    async def run_child(text: str) -> str:
        result = await replace(child).run(text, max_turns=child_max_turns)
        if result.output_text is None:
            raise RunError("Child returned no final text", code="missing_output")
        return result.output_text

    async def start(arguments: dict[str, Any]) -> str:
        text = arguments.get("input")
        if len(arguments) != 1 or not isinstance(text, str) or not text.strip():
            raise RunError("start_agent requires nonempty input text", code="invalid_step")
        if len(tasks) >= max_children:
            raise RunError("Generic child total limit reached", code="invalid_step")
        if sum(not task.done() for task in tasks.values()) >= max_active:
            raise RunError("Generic child active limit reached", code="invalid_step")
        # Reserve the ID and slot without yielding, including simultaneous starts.
        identifier = f"agent-{len(tasks) + 1}"
        tasks[identifier] = asyncio.create_task(run_child(text))
        return identifier

    async def collect(arguments: dict[str, Any]) -> str:
        identifier = arguments.get("id")
        if len(arguments) != 1 or not isinstance(identifier, str) or identifier not in tasks:
            raise RunError("collect_agent requires a known child ID", code="invalid_step")
        return await tasks[identifier]

    controls = [
        FunctionTool(
            name=name,
            description=description,
            parameters={
                "type": "object",
                "properties": {field: {"type": "string"}},
                "required": [field],
                "additionalProperties": False,
            },
            handler=handler,
        )
        for name, description, field, handler in (
            ("start_agent", "Start a child task and return its ID.", "input", start),
            ("collect_agent", "Wait for a child and return its final text.", "id", collect),
        )
    ]
    parent = replace(manager, tools=[*manager.tools, *controls])
    try:
        return await parent.run(prompt, max_turns=max_turns)
    finally:
        for task in tasks.values():
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks.values(), return_exceptions=True)
