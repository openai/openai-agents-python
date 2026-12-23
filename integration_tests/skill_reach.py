"""Evaluate direct skill selection with the optional Google Skill Reach package."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Any

from openai import AsyncOpenAI

from agents import (
    Agent,
    MaxTurnsExceeded,
    Model,
    ModelSettings,
    OpenAIResponsesModel,
    RunConfig,
    Runner,
    ToolCallOutputItem,
)
from agents.components import Skill
from agents.experimental.components import Skills
from agents.run_config import CallModelData, ModelInputData

from ._skill_eval import Catalog, cases, selection_skills

# Keep the historical selection instruction for the opt-in stress test.
TASK = (
    "Decide whether a skill applies to the request below. Consult the applicable skill "
    "before answering. If none applies or clarification is needed, do not open a skill. "
    "Do not perform the underlying task. Reply briefly.\n\n"
)


@dataclass(frozen=True)
class Read:
    name: str | None
    succeeded: bool
    delivered: bool


@dataclass(frozen=True)
class Trace:
    reads: tuple[Read, ...]
    tools: tuple[str, ...]
    turns: int
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    exhausted: bool

    @property
    def selections(self) -> tuple[str, ...]:
        # Preserve unknown attempts without persisting arbitrary model arguments.
        return tuple(r.name or "<unknown>" for r in self.reads)


async def probe(
    skills: Sequence[Skill],
    query: str,
    model: Model,
    *,
    catalog: Catalog = "full",
    max_turns: int = 5,
    settings: ModelSettings | None = None,
    stress: bool = False,
) -> Trace:
    """Collect ordered attempts, exact tool results and receipt in later model input."""
    documents = {s.name: s.markdown for s in skills}
    if len(documents) != len(skills):
        raise ValueError("Reach requires unique skill names.")
    requests: list[dict[str, Any]] = []

    def observe(data: CallModelData[Any]) -> ModelInputData:
        requests.append(
            {
                it["call_id"]: it["output"]
                for it in data.model_data.input
                if isinstance(it, dict) and it.get("type") == "function_call_output"
            }
        )
        return data.model_data

    agent = Agent(
        name="Selection",
        model=model,
        skills=skills,
        experimental={"components": [Skills(catalog)]},
        model_settings=settings or ModelSettings(store=False),
    )
    exhausted = False
    try:
        run = await Runner.run(
            agent,
            TASK + query if stress else query,
            max_turns=max_turns,
            run_config=RunConfig(tracing_disabled=True, call_model_input_filter=observe),
        )
    except MaxTurnsExceeded as exc:
        if exc.run_data is None:
            raise
        run = exc.run_data
        exhausted = True
    outputs = {
        it.raw_item["call_id"]: it.output
        for it in run.new_items
        if isinstance(it, ToolCallOutputItem)
        and isinstance(it.raw_item, dict)
        and it.raw_item.get("type") == "function_call_output"
    }
    reads = []
    tools = []
    for i, response in enumerate(run.raw_responses):
        for call in response.output:
            if call.type != "function_call":
                continue
            if call.name == "list_skills":
                tools.append(call.name)
            if call.name != "read_skill":
                continue
            tools.append(call.name)
            try:
                args = json.loads(call.arguments)
            except ValueError:
                args = None
            key = args.get("skill_name") if isinstance(args, dict) else None
            if not isinstance(key, str) or key not in documents:
                reads.append(Read(None, False, False))
                continue
            body = documents[key]
            # A package can append reader instructions. Check the whole procedure here,
            # then compare the complete tool result with what reached a later request.
            output = outputs.get(call.call_id)
            ok = isinstance(output, str) and (output == body or output.startswith(body + "\n\n"))
            reads.append(
                Read(
                    key,
                    ok,
                    ok and any(req.get(call.call_id) == output for req in requests[i + 1 :]),
                )
            )
    u = run.context_wrapper.usage
    return Trace(
        tuple(reads),
        tuple(tools),
        len(requests),
        u.input_tokens,
        u.input_tokens_details.cached_tokens,
        u.output_tokens,
        exhausted,
    )


def sdk_runtime(
    model_name: str,
    *,
    catalog: Catalog = "full",
    max_turns: int = 5,
    model_factory: Callable[[], Model] | None = None,
    settings: ModelSettings | None = None,
    stress: bool = False,
    record: Callable[[str, Trace], None] | None = None,
) -> Any:
    """Build a synchronous Reach runtime for trusted catalogs. Supply a fresh model per probe."""
    from reach.runtime import AgentOptions, AgentRuntime, CatalogFit, SelectionOutcome

    class SDKRuntime(AgentRuntime):
        name = "agents-sdk-" + catalog + ("-stress" if stress else "-natural")

        names_only = catalog == "compact"

        def fit(self, catalog: Any, skills: Iterable[Any]) -> Any:
            # Reach describes the initial listing. All names remain available for later reads.
            if self.names_only:
                return CatalogFit(
                    truncated=len(catalog.skills),
                    elided_skills=catalog.skills,
                    asked=len(catalog.skills),
                    unit="initial descriptions",
                    remedy="Choose Full to show descriptions initially",
                )
            return CatalogFit()

        def install(self, catalog: Any, skills: Iterable[Any], workdir: Path) -> Path:
            by_name = {}
            for skill in skills:
                if skill.name in by_name:
                    raise ValueError("Reach requires unique skill names.")
                by_name[skill.name] = skill
            # Selection studies need only SKILL.md, even when a package bundles other files.
            self.documents = tuple(
                Skill.from_directory(by_name[k].path, allow_resources=False) for k in catalog.skills
            )
            if any(
                (s.name, s.description) != (k, by_name[k].description)
                for s, k in zip(self.documents, catalog.skills, strict=True)
            ):
                raise ValueError("The local skill metadata differs from the Reach catalog.")
            self._resident = tuple(s.name for s in self.documents)
            return workdir

        async def _run(self, text: str) -> Trace:
            async def run(model: Model) -> Trace:
                return await probe(
                    self.documents,
                    text,
                    model,
                    catalog=catalog,
                    max_turns=self.max_turns,
                    settings=settings,
                    stress=stress,
                )

            if model_factory is not None:
                return await run(model_factory())
            if os.environ.get("OPENAI_API_KEY_SOURCE") != "service-account":
                raise RuntimeError("A service account is required.")
            async with AsyncOpenAI(
                max_retries=0, base_url="https://api.openai.com/v1", timeout=90
            ) as client:
                return await run(OpenAIResponsesModel(self.model, client))

        def select(self, query_text: str, workdir: Path, target_skill: str | None = None) -> Any:
            # Labels belong to the scorer. Never send them to the model or stop on a hit.
            start = perf_counter()
            try:
                trace = asyncio.run(self._run(query_text))
                if record is not None:
                    record(query_text, trace)
            except Exception as exc:
                return SelectionOutcome(error=type(exc).__name__, observed_catalog=self._resident)
            return SelectionOutcome(
                invoked_skills=trace.selections,
                observed_catalog=self._resident,
                turns_taken=trace.turns,
                observed_tools=trace.tools,
                prompt_tokens=trace.input_tokens,
                duration_ms=max(1, round((perf_counter() - start) * 1000)),
                error="MaxTurnsExceeded" if trace.exhausted else None,
            )

    return SDKRuntime(options=AgentOptions(model=model_name, max_turns=max_turns, early_exit=False))


def selection_study(directory: Path, runtime: Any) -> Any:
    """Evaluate the repository's synthetic panel in a fresh, private directory."""
    from reach.config import RunConfig as StudyConfig
    from reach.models import (
        Catalog as StudyCatalog,
        CatalogMode,
        Query,
        QueryKind,
        Skill as Document,
    )
    from reach.queries import QuerySet
    from reach.run import Composition, evaluate

    docs = []
    for s in sorted(selection_skills(), key=lambda s: s.name):
        folder = directory / "catalog" / s.name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            f"---\nname: {s.name}\ndescription: {json.dumps(s.description)}\n---\n{s.markdown}\n",
            encoding="utf-8",
        )
        docs.append(Document(name=s.name, description=s.description, path=folder))
    queries = tuple(
        Query(
            query_id=c.name,
            text=c.prompt,
            expected_skill=c.target,
            kind=QueryKind.IMPLICIT if c.target else QueryKind.OUT_OF_SCOPE,
        )
        for c in cases("selection")
    )
    config = StudyConfig.model_validate(
        {
            "runtime": {"agent": runtime.name, "early_exit": False, "max_turns": runtime.max_turns},
            "plan": {"attempts": 1, "retries": 0, "workers": 1},
            "study": {"workdir": directory / "work", "partial": True},
        }
    )
    composition = Composition(
        config=config,
        skills=tuple(docs),
        catalog=StudyCatalog(
            id="selection", mode=CatalogMode.ALL, skills=tuple(d.name for d in docs)
        ),
        query_set=QuerySet(catalog_id="selection", queries=queries),
    )
    return evaluate(
        config,
        runtime=runtime,
        composed=composition,
        resume=False,
        allow_truncation=runtime.names_only,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--catalog", choices=["full", "compact"], default="full")
    parser.add_argument(
        "--stress",
        action="store_true",
        help="Prepend an explicit skill selection task instead of sending each request as written.",
    )
    args = parser.parse_args()
    if (
        os.environ.get("OPENAI_API_KEY_SOURCE") != "service-account"
        or "OPENAI_API_KEY" not in os.environ
    ):
        raise SystemExit("A service account is required.")
    from reach.metrics import classification_report

    runtime = sdk_runtime(args.model, catalog=args.catalog, stress=args.stress)
    with tempfile.TemporaryDirectory() as directory:
        study = selection_study(Path(directory), runtime)
    report = classification_report(study.results, study.query_set.queries)
    print(report.model_dump_json(indent=2))
    return int(bool(report.errors))


if __name__ == "__main__":
    raise SystemExit(main())
