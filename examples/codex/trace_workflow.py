import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from openai_agents import Agent
from openai_agents.codex import RunResult
from openai_agents.codex.extensions.output import accept_output
from openai_agents.codex.extensions.tracing import trace_stream
from openai_agents.codex.testing import mock_responses

SOURCES = {"report-42": "The library opens at 9 AM."}
QUESTION = "What time does the library open? Reference ticket 732."


async def write_brief(provider: TracerProvider, destination: Path) -> None:
    tracer = provider.get_tracer("briefs")
    evidence: str | None = None

    def check_source(result: RunResult) -> str:
        nonlocal evidence
        source_id = result.final_output
        if source_id is None or source_id not in SOURCES:
            raise ValueError("Unknown source")
        evidence = SOURCES[source_id]
        return evidence

    async def verify(text: str) -> bool:
        with tracer.start_as_current_span("review"):
            return evidence is not None and text == evidence

    with tracer.start_as_current_span(
        "brief", record_exception=False, set_status_on_exception=False
    ):
        with tracer.start_as_current_span("route"):
            researcher = Agent(
                model="fixture", instructions="Return the relevant report ID.", subagents=False
            )
            lookup = researcher.as_tool(
                "find_source",
                "Find the opening hours in the approved reports.",
                custom_output_extractor=check_source,
            )
            manager = Agent(
                model="fixture",
                instructions="Use find_source and quote its answer exactly.",
                tools=[lookup],
                subagents=False,
            )

        async with trace_stream(manager.stream(QUESTION), tracer=tracer) as events:
            accepted = await accept_output(events, check=verify)

        with tracer.start_as_current_span("deliver"):
            await asyncio.to_thread(destination.write_text, accepted.text, encoding="utf-8")


def main() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    try:
        with TemporaryDirectory() as folder, mock_responses(Path(folder)) as model:
            model.call("find_source", {"input": "Library opening hours"})
            model.reply("report-42")
            model.reply(SOURCES["report-42"])
            destination = Path(folder) / "brief.txt"
            asyncio.run(asyncio.wait_for(write_brief(provider, destination), timeout=30))
            assert destination.read_text(encoding="utf-8") == SOURCES["report-42"]

        spans = exporter.get_finished_spans()
        by_name = {span.name: span for span in spans}
        for name in ("route", "codex.run", "review", "deliver"):
            assert by_name[name].parent == by_name["brief"].context
        for span in spans:
            payload = span.to_json()
            assert "ticket 732" not in payload and "report-42" not in payload
            assert SOURCES["report-42"] not in payload
        print("Delivered one verified brief. The trace contains no sample inputs or answers.")
    finally:
        provider.shutdown()


if __name__ == "__main__":
    main()
