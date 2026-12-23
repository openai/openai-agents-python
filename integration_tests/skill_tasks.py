"""Optional SkillsBench and Skill-Use adapters for caller-isolated task workspaces."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from agents import Agent, Model, ModelSettings, RunConfig, Runner, Skill, ToolCallOutputItem, Usage
from agents.components import Skills
from agents.decorators import tool
from agents.run_config import CallModelData, ModelInputData

Catalog = Literal["full", "compact"]
Execute = Callable[[str], Awaitable[str]]


@dataclass(frozen=True)
class Step:
    call_id: str
    name: str
    arguments: dict[str, Any]
    result: str | None
    delivered: bool


@dataclass(frozen=True)
class Trial:
    answer: str
    steps: list[Step]
    usage: Usage
    turns: int
    skills: list[str]


async def run_skillsbench(
    task_markdown: str,
    *,
    skills: Sequence[Skill],
    catalog: Catalog | None,
    model: Model,
    execute: Execute,
    settings: ModelSettings | None = None,
    max_turns: int = 20,
) -> Trial:
    """Run the instruction below task.md metadata. Verify in the caller's isolated environment.

    For the control, pass catalog=None and an environment without any skill files.
    For the other arms, expose bundled files without a second copy of SKILL.md.
    """
    header, separator, prompt = task_markdown.replace("\r\n", "\n").partition("\n---\n")
    if not header.startswith("---\n") or not separator or not prompt.strip():
        raise ValueError("Expected a SkillsBench task with front matter and an instruction.")
    return await _run(
        prompt.strip(),
        skills=skills if catalog else (),
        catalog=catalog or "full",
        model=model,
        execute=execute,
        settings=settings,
        max_turns=max_turns,
    )


async def run_skill_use(
    prompt: str,
    *,
    skill: Skill,
    catalog: Catalog,
    model: Model,
    execute: Execute,
    settings: ModelSettings | None = None,
    max_turns: int = 20,
) -> Trial:
    """Use the benchmark's generated prompt and a single discoverable target."""
    return await _run(
        prompt,
        skills=[skill],
        catalog=catalog,
        model=model,
        execute=execute,
        settings=settings,
        max_turns=max_turns,
    )


async def _run(
    prompt: str,
    *,
    skills: Sequence[Skill],
    catalog: Catalog,
    model: Model,
    execute: Execute,
    settings: ModelSettings | None,
    max_turns: int,
) -> Trial:
    @tool(failure_error_function=None)
    async def bash(command: str) -> str:
        """Run a bash command in the task workspace. Use it to inspect, edit and test files."""
        return await execute(command)

    documents = {skill.name: skill.markdown for skill in skills}
    requests: list[dict[str, Any]] = []

    def observe(data: CallModelData[Any]) -> ModelInputData:
        requests.append(
            {
                item["call_id"]: item["output"]
                for item in data.model_data.input
                if isinstance(item, dict) and item.get("type") == "function_call_output"
            }
        )
        return data.model_data

    agent = Agent(
        name="Task",
        model=model,
        tools=[bash],
        skills=skills,
        experimental={"components": [Skills(catalog)]} if skills else None,
        model_settings=settings or ModelSettings(store=False),
    )
    run = await Runner.run(
        agent,
        prompt,
        max_turns=max_turns,
        run_config=RunConfig(tracing_disabled=True, call_model_input_filter=observe),
    )
    outputs = {
        item.raw_item["call_id"]: item.output
        for item in run.new_items
        if isinstance(item, ToolCallOutputItem)
        and isinstance(item.raw_item, dict)
        and item.raw_item.get("type") == "function_call_output"
    }
    steps = []
    for turn, response in enumerate(run.raw_responses):
        for call in response.output:
            if call.type != "function_call":
                continue
            args = json.loads(call.arguments)
            result = outputs.get(call.call_id)
            delivered = isinstance(result, str) and any(
                req.get(call.call_id) == result for req in requests[turn + 1 :]
            )
            if call.name == "read_skill":
                body = documents.get(args.get("skill_name"))
                delivered = bool(
                    delivered
                    and isinstance(result, str)
                    and body
                    and (result == body or result.startswith(body + "\n\n"))
                )
            steps.append(Step(call.call_id, call.name, args, result, delivered))
    return Trial(run.final_output, steps, run.context_wrapper.usage, len(requests), list(documents))


def skill_use_trace(trial: Trial, *, model: str) -> Iterator[dict[str, Any]]:
    """Encode the scorer's stream format, retaining calls and results by ID.

    The official trigger detects attempts. Check Step.delivered separately for body receipt.
    """
    yield {
        "type": "system",
        "subtype": "init",
        "model": model,
        "skills": trial.skills,
        "tools": ["Skill", "Bash"],
    }
    for index, step in enumerate(trial.steps):
        if step.result is None:
            raise ValueError("Cannot score a trace with missing tool results.")
        name, args = step.name, step.arguments
        if name == "read_skill":
            name, args = "Skill", {"skill": args["skill_name"]}
        elif name == "bash":
            name = "Bash"
        for event in (
            {
                "type": "content_block_start",
                "content_block": {"type": "tool_use", "id": step.call_id, "name": name},
            },
            {
                "type": "content_block_delta",
                "delta": {"type": "input_json_delta", "partial_json": json.dumps(args)},
            },
            {"type": "content_block_stop"},
        ):
            yield {"type": "stream_event", "event": {"index": index, **event}}
        yield {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": step.call_id, "content": step.result}
                ]
            },
        }
    yield {"type": "result", "result": trial.answer, "num_turns": trial.turns, "is_error": False}
