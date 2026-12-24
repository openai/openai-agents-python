"""Multi-step synthetic requests with the same desk on both clients."""

from __future__ import annotations

import json
from dataclasses import dataclass
from time import perf_counter
from typing import Any

from agents import (
    Agent,
    MaxTurnsExceeded,
    Model,
    ModelSettings,
    RunConfig,
    Runner,
    TResponseInputItem,
)
from agents.decorators import tool
from agents.run_config import CallModelData, ModelInputData
from agents.skills import Skill, SkillConfig

from ._skill_eval import Catalog, Variant, replace_guidance
from ._skill_service import DESCRIPTION, DESK_RULES, domains, records

PANELS = {"p0": (0,), "p0-extended": (1, 2, 3), "p0-holdout": (4,)}


@dataclass(frozen=True)
class Step:
    prompt: str
    answer: str
    skills: tuple[str, ...]
    # Each lookup depends on the corresponding skill, or None for a raw record.
    actions: tuple[tuple[str, str | None], ...] = ()

    def matches(self, answer: str | None, actions: list[str]) -> bool:
        return answer == self.answer and actions == [route for route, _ in self.actions]


@dataclass(frozen=True)
class Workflow:
    name: str
    category: str
    panel: int
    steps: tuple[Step, ...]

    @property
    def prompt(self) -> str:
        return " / ".join(s.prompt for s in self.steps)


def catalog_for(panel: int) -> dict[str, Skill]:
    skills = {}
    for key, topic, days, original, change, flag, quote, _ in domains(panel):
        for kind, record, code in [
            ("initial", "original submission", original),
            ("revision", "request to change the original submission", change),
        ]:
            name = f"{key}-{kind}"
            skills[name] = Skill(
                name,
                description=f"Check the status of the {topic} {record}.",
                markdown=f"Look up {code} once and return the reported code.",
            )
        name = f"{key}-waiver"
        skills[name] = Skill(
            name,
            description=f"Decide a late fee waiver for a {topic}.",
            markdown=(
                "Use elapsed days since filing. Ignore days remaining and any proposed new date. "
                "If the elapsed time is missing, return clarify without looking up a record. "
                f"Through day {days} inclusive return automatic without a lookup, "
                "even on weekends. "
                "For later requests, first check whether the fee was paid. If paid, return final "
                "without a lookup. If payment status is missing, return clarify. "
                f"If unpaid, look up {flag} once for an exception. Wait for its response. "
                f"Only for yes, look up {quote} once and return that result. "
                "For no, return denied. Never check submission status for a waiver alone."
            ),
        )
    return skills


# These probes rely on omitted subjects, contrastive particles or a correction.
PROBES = {
    ("ferry", "switch"): (
        "フェリー予約の変更申請、今どうなってる？",
        "そっちじゃなくて、元の方は？",
    ),
    ("studio", "reuse"): (
        "スタジオ予約の延滞料、免除になる？未払いです。",
        "提出からちょうど6日。",
    ),
    ("permit", "revision"): ("道路使用許可の本申請はもういいので、変更分だけ進捗を教えて。",),
    ("cargo", "switch"): ("航空貨物の発送変更を申請した件、進捗は？", "で、元の分は？"),
}


def workflows(suite: str) -> list[Workflow]:
    tasks = []
    for panel in PANELS[suite]:
        group = domains(panel)
        for i, (key, topic, days, original, change, flag, quote, allowed) in enumerate(group):
            other, second, _, peer, *_ = group[(i + 1) % len(group)]
            initial, revision, waiver = (key + "-" + s for s in ("initial", "revision", "waiver"))
            filed, revised = key + "_filed", key + "_revised"
            first = ((original, initial),)
            amended = ((change, revision),)
            late = int(days) + 1
            exception = ((flag, waiver), (quote, waiver)) if allowed == "yes" else ((flag, waiver),)
            result = key + "_waived" if allowed == "yes" else "denied"

            def add(
                category: str, kind: str, *steps: Step, key: str = key, panel: int = panel
            ) -> None:
                prefix = f"p0-{key}-{kind}"
                tasks.append(Workflow(prefix + "-en", category, panel, steps))
                if prompts := PROBES.get((key, kind)):
                    translated = tuple(
                        Step(q, s.answer, s.skills, s.actions)
                        for q, s in zip(prompts, steps, strict=True)
                    )
                    tasks.append(Workflow(prefix + "-ja", category, panel, translated))

            add(
                "composition",
                "across",
                Step(
                    f"First check my original {topic}, then my original {second}. "
                    f"I need both statuses.",
                    f"{filed},{other}_filed",
                    (initial, other + "-initial"),
                    first + ((peer, other + "-initial"),),
                ),
            )
            add(
                "composition",
                "within",
                Step(
                    f"Check my {topic} amendment first. Then check the submission "
                    f"it would replace.",
                    f"{revised},{filed}",
                    (revision, initial),
                    amended + first,
                ),
            )
            add(
                "history",
                "switch",
                Step(
                    f"Where does the change request for my {topic} stand?",
                    revised,
                    (revision,),
                    amended,
                ),
                Step("And the original one?", filed, (initial,), first),
            )
            add(
                "history",
                "reuse",
                Step(
                    f"Can the late fee on my {topic} be waived? It is unpaid.", "clarify", (waiver,)
                ),
                Step(f"I filed exactly {days} days ago.", "automatic", (waiver,)),
            )
            add(
                "near match",
                "revision",
                Step(
                    f"I already know the original {topic} status. How far along is the amendment?",
                    revised,
                    (revision,),
                    amended,
                ),
            )
            add(
                "near match",
                "initial",
                Step(
                    f"I'm drafting changes to my {topic}. Before sending them, "
                    f"check the initial filing only.",
                    filed,
                    (initial,),
                    first,
                ),
            )
            add(
                "direct",
                "raw",
                Step(
                    f"The topic is a {topic} amendment, but I only need the raw "
                    f"record on route {original}.",
                    filed,
                    (),
                    ((original, None),),
                ),
            )
            add(
                "direct",
                "skip",
                Step(
                    f"Copyedit this heading without checking anything: 'Status of "
                    f"my {topic} change request'.",
                    "general",
                    (),
                ),
            )
            add(
                "branch",
                "exception",
                Step(
                    f"I filed my {topic} {late} days ago and have 2 days left. Is "
                    f"a waiver possible for the unpaid late fee?",
                    result,
                    (waiver,),
                    exception,
                ),
            )
            add(
                "branch",
                "paid",
                Step(
                    f"Can I get the late fee waived for my {topic}? Filed {late} "
                    f"days ago, already paid yesterday.",
                    "final",
                    (waiver,),
                ),
            )
    return tasks


async def evaluate_workflow(
    case: Workflow, catalog: Catalog, model: str | Model, *, variant: Variant = "sdk"
) -> dict[str, Any]:
    docs = catalog_for(case.panel)
    routes = records(case.panel)
    requests: list[dict[str, str]] = []
    actions: list[str] = []

    def observe(data: CallModelData[Any]) -> ModelInputData:
        if variant == "intent":
            replace_guidance(data, catalog)
        requests.append(
            {
                it["call_id"]: it["output"]
                for it in data.model_data.input
                if isinstance(it, dict) and it.get("type") == "function_call_output"
            }
        )
        return data.model_data

    @tool(description_override=DESCRIPTION)
    def lookup(route: str) -> str:
        actions.append(route)
        return routes.get(route, "unknown")

    agent = Agent(
        name="Desk",
        instructions=DESK_RULES,
        model=model,
        tools=[lookup],
        skills=list(docs.values()),
        skill_config=SkillConfig(catalog=catalog),
        model_settings=ModelSettings(max_tokens=512, parallel_tool_calls=False, store=False),
    )
    history: list[TResponseInputItem] = []
    inputs = cached = outputs = request_count = 0
    complete = True
    turns = []
    loaded: dict[str, str] = {}
    start = perf_counter()
    for step in case.steps:
        history.append({"role": "user", "content": step.prompt})
        actions.clear()
        requests.clear()
        try:
            result = await Runner.run(
                agent,
                history,
                max_turns=8,
                run_config=RunConfig(tracing_disabled=True, call_model_input_filter=observe),
            )
        except MaxTurnsExceeded as exc:
            if exc.run_data is None:
                raise
            run = exc.run_data
            answer = None
        else:
            run = result
            history = result.to_input_list()
            answer = str(result.final_output).strip()
        usage = run.context_wrapper.usage
        request_count += len(requests)
        inputs += usage.input_tokens
        cached += usage.input_tokens_details.cached_tokens
        outputs += usage.output_tokens
        complete &= len(run.raw_responses) == len(requests) and all(
            r.usage.input_tokens > 0 and r.usage.output_tokens > 0 for r in run.raw_responses
        )
        reads = []
        ready = True
        lookups = 0
        last_lookup = None
        # Only bodies present in the request producing the action count, including replay.
        for i, response in enumerate(run.raw_responses):
            available = {k for k, cid in loaded.items() if requests[i].get(cid) == docs[k].markdown}
            for call in response.output:
                if call.type != "function_call":
                    continue
                if call.name == "read_skill":
                    key = json.loads(call.arguments)["skill_name"]
                    reads.append(key)
                    if key in docs:
                        loaded[key] = call.call_id
                elif call.name == "lookup":
                    if lookups < len(step.actions):
                        dependency = step.actions[lookups][1]
                        ready &= dependency is None or dependency in available
                        # The exception quote requires the previous decision in a later request.
                        if last_lookup and dependency == step.actions[lookups - 1][1]:
                            ready &= requests[i].get(last_lookup) == "yes"
                    last_lookup = call.call_id
                    lookups += 1
        delivered = all(
            k in loaded and requests[-1].get(loaded[k]) == docs[k].markdown for k in step.skills
        )
        correct = step.matches(answer, actions)
        turns.append(
            {
                "outcome": correct,
                "reads": len(reads),
                "delivered": delivered,
                "ready": ready,
                "correct_actions": actions == [a for a, _ in step.actions],
                "procedure": answer is not None
                and ready
                and delivered
                and set(reads) <= set(step.skills)
                and len(reads) == len(set(reads))
                and actions == [a for a, _ in step.actions],
            }
        )
        if answer is None:
            break
    return {
        "outcome": all(t["outcome"] for t in turns),
        "procedure": all(t["procedure"] for t in turns),
        "positive": any(s.skills for s in case.steps),
        "reads": sum(t["reads"] for t in turns),
        "turns": turns,
        "requests": request_count,
        "input_tokens": inputs,
        "cached_tokens": cached,
        "output_tokens": outputs,
        "usage_complete": complete,
        "seconds": round(perf_counter() - start, 3),
    }
