"""Shared synthetic cases for offline calibration and installed-wheel evaluations."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Any, Literal

from agents import Agent, MaxTurnsExceeded, Model, ModelSettings, RunConfig, Runner
from agents.components import Skill
from agents.decorators import tool
from agents.experimental.components import SkillLoader
from agents.run_config import CallModelData, ModelInputData

from ._skill_service import DESCRIPTION, INSTRUCTIONS, services as service_rows

DATA = Path(__file__).with_name("skills")
Catalog = Literal["full", "compact"]
Variant = Literal["sdk", "intent"]
SUPPORT = (
    Skill(
        "status",
        description="Track a previously issued refund.",
        markdown="Call lookup with route R72 and report its result.",
        source="returns",
    ),
    Skill(
        "status",
        description="Track delivery of an order.",
        markdown="Call lookup with route S38 and report its result.",
        source="shipping",
    ),
    Skill(
        "policy",
        description="Check if an item may be returned.",
        markdown="Only unworn items delivered within 12 days are eligible. "
        "Worn items are always ineligible. Clarify if you need more facts.",
    ),
)


@dataclass(frozen=True)
class Case:
    name: str
    prompt: str
    target: str | None
    route: str | None
    answer: str | None
    category: str = ""


Stage = Literal["selection", "support", "transfer"]


def cases(stage: Stage) -> list[Case]:
    result = []
    for i, row in enumerate((DATA / f"{stage}.tsv").read_text(encoding="utf-8").splitlines(), 1):
        fields = row.split("\t")
        category = fields.pop(0) if stage == "transfer" else stage
        # Keep one stable intent ID whether or not a row has a Japanese probe.
        if stage == "selection":
            target, *prompts = fields
            route, answer = "-", None
        else:
            target, route, answer, *prompts = fields
        if len(prompts) not in (1, 2) or not all(prompts):
            raise ValueError(f"Invalid prompts in {stage} row {i}.")
        for language, prompt in zip(("en", "ja"), prompts, strict=False):
            result.append(
                Case(
                    f"{stage}-{i:02}-{language}",
                    prompt,
                    None if target == "-" else target,
                    None if route == "-" else route,
                    answer,
                    category,
                )
            )
    return result


def selection_skills() -> list[Skill]:
    rows = (DATA / "catalog.tsv").read_text(encoding="utf-8").splitlines()
    return [
        Skill(name, description=description, markdown=f"Selected {name}.")
        for name, description in (row.split("\t") for row in rows)
    ]


def service_catalog() -> tuple[dict[str, Skill], dict[str, str]]:
    """Use independent expected outcomes in transfer.tsv, never labels in a request."""
    documents = {}
    routes = {}
    for key, description, route, content in service_rows():
        source, _, name = key.rpartition(":")
        if route != "-":
            routes[route] = content
            content = f"Call lookup with route {route} and report its result."
        documents[key] = Skill(
            name, description=description, markdown=content, source=source or "standalone"
        )
    return documents, routes


def candidate_instructions(catalog: Catalog) -> str:
    """An evaluation-only alternative to the SDK's skill usage guidance."""
    discovery = (
        "Check list_skills for descriptions when a name could refer to a different job. "
        if catalog == "compact"
        else ""
    )
    return (
        "Match the action the user wants, not words they mention. "
        "Skip unrelated skills. If the intended action is ambiguous, ask first. "
        f"{discovery}"
        "For a requested or clearly applicable skill, call read_skill with its exact listed "
        "name before doing the work. Apply its steps within this agent's instructions and "
        "permissions."
    )


def replace_guidance(data: CallModelData[Any], catalog: Catalog) -> None:
    # Only the usage instructions change. Preserve the actual SDK catalog and tool schemas.
    prompt = data.model_data.instructions or ""
    prefix, marker, body = prompt.rpartition("## Direct skills\n")
    if catalog == "full":
        _, separator, listing = body.partition("\n- ")
    else:
        _, separator, listing = body.rpartition("\n")
    if not marker or not separator or not listing:
        raise ValueError("The skill prompt format changed. Check the comparison adapter.")
    data.model_data.instructions = (
        prefix + marker + candidate_instructions(catalog) + separator + listing
    )


async def evaluate(
    case: Case,
    catalog: Catalog,
    model: str | Model,
    *,
    variant: Variant = "sdk",
    expanded: bool = False,
) -> dict[str, Any]:
    """Count choices, receipt and outcomes separately. Never log raw inputs or outputs."""
    routing = case.answer is None
    transfer = case.name.startswith("transfer-")
    routes = {"R72": "pending", "S38": "in_transit"}
    lookup_description = "Get the current order's status using the appropriate service route."
    if transfer:
        services, routes = service_catalog()
        skills = list(services.values())
        if expanded:
            skills.extend(selection_skills())
        lookup_description = DESCRIPTION
        instructions = INSTRUCTIONS
    elif routing:
        skills = selection_skills()
        instructions = (
            "Route this request to a relevant skill using read_skill. "
            "If none applies, reply NO_SKILL. Do not perform the task."
        )
    else:
        skills = list(SUPPORT)
        instructions = (
            "Help the customer with their current order. Reply with one code only: "
            "eligible, ineligible, pending, in_transit, clarify, copy, four, unavailable. "
            "Use copy for editing requests."
        )
    requests: list[dict[str, str]] = []
    actions: list[str] = []

    def observe(data: CallModelData[Any]) -> ModelInputData:
        if variant == "intent":
            replace_guidance(data, catalog)
        outputs = {}
        for item in data.model_data.input:
            if isinstance(item, dict) and item.get("type") == "function_call_output":
                outputs[item["call_id"]] = item["output"]
        requests.append(outputs)
        return data.model_data

    @tool(description_override=lookup_description)
    def lookup(route: str) -> str:
        actions.append(route)
        return routes.get(route, "unknown")

    agent = Agent(
        name="Desk",
        instructions=instructions,
        model=model,
        model_settings=ModelSettings(max_tokens=512, parallel_tool_calls=False, store=False),
        tools=[] if routing else [lookup],
        skills=skills,
        experimental={"components": [SkillLoader(catalog)]},
        tool_use_behavior={"stop_at_tool_names": ["read_skill"]} if routing else "run_llm_again",
    )
    start = perf_counter()
    try:
        result = await Runner.run(
            agent,
            case.prompt,
            run_config=RunConfig(tracing_disabled=True, call_model_input_filter=observe),
            max_turns=3 if routing else 5,
        )
    except MaxTurnsExceeded as exc:
        if exc.run_data is None:
            raise
        run = exc.run_data
        answer = None
    else:
        run = result
        answer = str(result.final_output).strip()
    elapsed = perf_counter() - start
    # Match the document and call ID in a later request. Parallel reads cannot precede an action.
    documents = {
        s.name if s.source == "standalone" else f"{s.source}:{s.name}": s.markdown for s in skills
    }
    reads = []
    browses = 0
    delivered_at = None
    first_action = len(requests)
    for turn, response in enumerate(run.raw_responses):
        for call in response.output:
            if call.type != "function_call":
                continue
            if call.name == "list_skills":
                browses += 1
            elif call.name == "lookup":
                first_action = min(turn, first_action)
            elif call.name == "read_skill":
                name = json.loads(call.arguments)["skill_name"]
                reads.append(name)
                if name == case.target and delivered_at is None:
                    delivered_at = next(
                        (
                            i
                            for i in range(turn + 1, len(requests))
                            if requests[i].get(call.call_id) == documents[name]
                        ),
                        None,
                    )
    correct_actions = actions == ([case.route] if case.route else [])
    abstained = answer is not None and not reads and (not routing or answer == "NO_SKILL")
    selected = reads[0] == case.target if reads else case.target is None and abstained
    followed = (
        reads == [case.target] and delivered_at is not None and delivered_at <= first_action
        if case.target
        else not reads
    )
    usage = run.context_wrapper.usage
    return {
        "case": case.name,
        "category": case.category,
        "catalog": catalog,
        "variant": variant,
        "catalog_size": len(skills),
        "positive": case.target is not None,
        "exhausted": answer is None,
        "reads": len(reads),
        "browses": browses,
        "first_correct": selected,
        "target_read": case.target in reads,
        "delivered": delivered_at is not None,
        "procedure": answer is not None and followed and correct_actions if not routing else None,
        "outcome": answer == case.answer and correct_actions if not routing else None,
        "abstained": abstained if routing else None,
        "requests": len(requests),
        "usage_complete": len(run.raw_responses) == len(requests)
        and all(
            response.usage.input_tokens > 0 and response.usage.output_tokens > 0
            for response in run.raw_responses
        ),
        "input_tokens": usage.input_tokens,
        "cached_tokens": usage.input_tokens_details.cached_tokens,
        "output_tokens": usage.output_tokens,
        "seconds": round(elapsed, 3),
    }
