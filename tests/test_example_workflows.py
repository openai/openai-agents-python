from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, Mock

import pytest
from openai.types.responses import (
    ResponseOutputItem,
    ResponseOutputMessage,
    ResponseOutputText,
    ResponseTextDeltaEvent,
)
from openai.types.responses.response_function_web_search import (
    ActionSearch,
    ActionSearchSource,
    ResponseFunctionWebSearch,
)
from openai.types.responses.response_output_text import AnnotationURLCitation
from pydantic import BaseModel

from agents import (
    Agent,
    AgentBase,
    AgentToolStreamEvent,
    AgentUpdatedStreamEvent,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    ItemHelpers,
    ModelBehaviorError,
    ModelSettings,
    OutputGuardrailTripwireTriggered,
    RawResponsesStreamEvent,
    RunContextWrapper,
    Runner,
    RunResult,
    UserError,
    input_guardrail,
    output_guardrail,
)
from agents.items import TResponseInputItem
from agents.sandbox.session import SandboxSession
from agents.testing import ModelCall, ModelStep, ScriptedModel, scripted_sandbox_session
from agents.tool import function_tool
from examples.agent_patterns import forcing_tool_use, llm_as_a_judge
from examples.financial_research_agent import manager as research
from examples.financial_research_agent.agents.verifier_agent import (
    VerificationIssue,
    VerificationResult,
)
from examples.financial_research_agent.agents.writer_agent import FinancialReportData
from examples.financial_research_agent.manager import (
    FinancialResearchManager,
    FinancialSearchEvidence,
    FinancialSource,
    _extract_financial_sources,
)
from examples.sandbox import sandbox_agents_as_tools as renewal
from examples.sandbox.basic import _import_docker_from_env
from examples.sandbox.docker.docker_runner import (
    _format_tool_call,
    _format_tool_output,
)
from examples.tools import web_search_filters
from examples.tools.web_search_filters import _normalized_source_urls
from examples.web_search_utils import extract_url_citations, extract_web_search_source_urls

from .test_responses import (
    get_final_output_message,
    get_function_tool_call,
    get_handoff_tool_call,
    get_text_input_item,
    get_text_message,
)


def test_web_search_source_urls_reject_decoded_reserved_delimiters() -> None:
    assert (
        _normalized_source_urls(
            ["https://developers.openai.com/api/docs/models/finding-the-right-model%3F.pls"]
        )
        == []
    )


def test_web_search_source_urls_are_canonical_and_domain_scoped() -> None:
    assert _normalized_source_urls(
        [
            "https://developers.openai.com/api/docs/models/gpt-5.6-sol?utm_source=openai",
            "https://developers.openai.com/api/docs/models/gpt-5.6-sol#pricing",
            "https://subdomain.developers.openai.com/api/docs/models/gpt-5.6-terra/",
            "https://developers.openai.com/assets/logo.svg",
            "https://user@developers.openai.com/api/docs/models/gpt-5.6-sol",
            "https://example.com/api/docs/models/gpt-5.6-sol",
        ]
    ) == [
        "https://developers.openai.com/api/docs/models/gpt-5.6-sol",
        "https://subdomain.developers.openai.com/api/docs/models/gpt-5.6-terra",
    ]


def test_web_search_metadata_distinguishes_citations_from_retrieved_sources() -> None:
    items = [
        {
            "raw_item": {
                "type": "web_search_call",
                "action": {
                    "type": "search",
                    "sources": [
                        {
                            "type": "url",
                            "url": "https://developers.openai.com/api/docs/models/gpt-5.6-sol",
                        },
                        {
                            "type": "url",
                            "url": "https://developers.openai.com/api/docs/models/gpt-5.6-terra",
                        },
                    ],
                },
            }
        },
        {
            "raw_item": {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": "Use Sol for the most demanding work.",
                        "annotations": [
                            {
                                "type": "url_citation",
                                "title": "GPT-5.6 Sol",
                                "url": (
                                    "https://developers.openai.com/api/docs/models/gpt-5.6-sol"
                                ),
                            }
                        ],
                    }
                ],
            }
        },
    ]

    assert extract_web_search_source_urls(items) == [
        "https://developers.openai.com/api/docs/models/gpt-5.6-sol",
        "https://developers.openai.com/api/docs/models/gpt-5.6-terra",
    ]
    assert [(citation.title, citation.url) for citation in extract_url_citations(items)] == [
        (
            "GPT-5.6 Sol",
            "https://developers.openai.com/api/docs/models/gpt-5.6-sol",
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("cite_final", [False, True], ids=["intermediate-only", "both"])
async def test_web_search_filters_uses_only_final_answer_citations(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], cite_final: bool
) -> None:
    sol = "https://developers.openai.com/api/docs/models/gpt-5.6-sol"
    terra = "https://developers.openai.com/api/docs/models/gpt-5.6-terra"

    def search(query: str, url: str) -> ResponseFunctionWebSearch:
        return ResponseFunctionWebSearch(
            id=f"ws_{query}",
            type="web_search_call",
            status="completed",
            action=ActionSearch(
                type="search", query=query, sources=[ActionSearchSource(type="url", url=url)]
            ),
        )

    def message(text: str, url: str | None) -> ResponseOutputMessage:
        part = ResponseOutputText(type="output_text", text=text, annotations=[])
        if url:
            part.annotations.append(
                AnnotationURLCitation(
                    type="url_citation", start_index=0, end_index=len(text), title=text, url=url
                )
            )
        return ResponseOutputMessage(
            id=f"msg_{text}", type="message", role="assistant", status="completed", content=[part]
        )

    model = ScriptedModel()
    model.enqueue(
        [
            search("sol", sol),
            message("Sol", sol),
            search("terra", terra),
            message("Terra", terra if cite_final else None),
        ]
    )
    real_run = Runner.run

    async def run(agent: Agent, input: str) -> RunResult:
        return await real_run(agent.clone(model=model), input)

    monkeypatch.setattr(Runner, "run", run)
    if not cite_final:
        with pytest.raises(RuntimeError, match="Expected at least one official inline citation"):
            await web_search_filters.main()
        assert not capsys.readouterr().out
    else:
        await web_search_filters.main()
        output = capsys.readouterr().out.split("### Cited sources ###")[1]
        cited, rest = output.split("### Retrieved model documentation ###")
        retrieved, answer = rest.split("### Final output ###")
        assert cited.strip() == f"- {terra}"
        assert retrieved.strip() == f"- {sol}\n- {terra}"
        assert answer.strip() == "Terra"
    model.assert_complete()


def test_financial_search_evidence_preserves_citations_and_retrieved_sources() -> None:
    sources = _extract_financial_sources(
        [
            {
                "raw_item": {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "annotations": [
                                {
                                    "type": "url_citation",
                                    "title": "Annual report",
                                    "url": "https://example.com/annual-report",
                                }
                            ],
                        }
                    ],
                }
            },
            {
                "raw_item": {
                    "type": "web_search_call",
                    "action": {
                        "sources": [
                            {"type": "url", "url": "https://example.com/annual-report"},
                            {"type": "url", "url": "https://example.com/earnings"},
                        ]
                    },
                }
            },
        ]
    )

    assert sources == [
        FinancialSource(title="Annual report", url="https://example.com/annual-report"),
        FinancialSource(
            title="https://example.com/earnings",
            url="https://example.com/earnings",
        ),
    ]


@pytest.mark.asyncio
async def test_financial_research_keeps_run_cutoff_through_revision_across_midnight(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clock = Mock()
    clock.now.return_value = datetime(2026, 4, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(research, "datetime", clock)
    printer = Mock()
    monkeypatch.setattr(research, "Printer", Mock(return_value=printer))
    manager = FinancialResearchManager()
    query = "Analyze the most recent quarter."
    url = "https://example.com/earnings?lang=en"
    summary = "Q1 results published on April 28. No confirmation of the latest period."

    def finish_planning(_call: ModelCall) -> ModelStep:
        clock.now.return_value = datetime(2026, 5, 2, 0, 0, 1, tzinfo=timezone.utc)
        plan = {"searches": [{"query": "earnings", "reason": "Check the period"}]}
        return ModelStep(output=[get_final_output_message(json.dumps(plan))])

    search = ResponseFunctionWebSearch(
        id="ws_1",
        type="web_search_call",
        status="completed",
        action=ActionSearch(
            type="search", query="earnings", sources=[ActionSearchSource(type="url", url=url)]
        ),
    )
    original_report = FinancialReportData(
        short_summary="Q1 is the latest.",
        markdown_report=f"Q1 is the latest ([results]({url})).",
        follow_up_questions=[],
    )
    revised_report = FinancialReportData(
        short_summary="The latest period is unconfirmed.",
        markdown_report=f"Q1 is documented ([results]({url})). The latest period is unconfirmed.",
        follow_up_questions=[],
    )
    rejected = VerificationResult(
        verified=False,
        issues=[
            VerificationIssue(
                claim="Q1 is the latest.",
                category="unsupported",
                explanation="Disclose the uncertainty in both the summary and report.",
                source_urls=[url],
            )
        ],
    )
    accepted = VerificationResult(verified=True, issues=[])
    model = ScriptedModel(
        [
            ModelStep.respond(finish_planning),
            [search, get_final_output_message(json.dumps({"summary": summary}))],
            [get_final_output_message(original_report.model_dump_json())],
            [get_final_output_message(rejected.model_dump_json())],
            [get_final_output_message(revised_report.model_dump_json())],
            [get_final_output_message(accepted.model_dump_json())],
        ]
    )
    for agent in (
        research.planner_agent,
        research.search_agent,
        research.writer_agent,
        research.verifier_agent,
    ):
        monkeypatch.setattr(agent, "model", model)

    clock.now.return_value = datetime(2026, 5, 1, 23, 59, 59, tzinfo=timezone.utc)
    await manager.run(query)
    assert all(call.args == (timezone.utc,) for call in clock.now.call_args_list)
    model.assert_complete()
    plan, search_input, draft, first_check, revision, recheck = [
        call.input[0]["content"] for call in model.calls
    ]
    for prompt in (plan, search_input):
        assert "Research cutoff (UTC): 2026-05-01" in prompt

    report_input = json.loads(draft)
    assert report_input["original_query"] == query
    assert report_input["research_cutoff"] == "2026-05-01"
    (evidence,) = report_input["evidence"]
    assert evidence["retrieved_at"] == "2026-05-02"
    assert evidence["summary"] == summary
    assert json.loads(revision.splitlines()[0]) == report_input
    assert original_report.model_dump_json() in revision
    assert rejected.model_dump_json() in revision
    for prompt, report in ((first_check, original_report), (recheck, revised_report)):
        assert json.loads(prompt) == {
            **report_input,
            "report": report.model_dump(mode="json"),
            "allowed_source_urls": [url],
        }
    printer.update_item.assert_any_call(
        "final_report", f"Report summary\n\n{revised_report.short_summary}", is_done=True
    )
    output = capsys.readouterr().out
    assert revised_report.markdown_report in output
    assert str(accepted) in output


@pytest.mark.asyncio
async def test_financial_report_fails_after_second_rejected_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = object.__new__(FinancialResearchManager)
    report = FinancialReportData(
        short_summary="Summary",
        markdown_report="Unsupported claim",
        follow_up_questions=[],
    )
    rejected = VerificationResult(
        verified=False,
        issues=[
            VerificationIssue(
                claim="Unsupported claim",
                category="unsupported",
                explanation="No supplied evidence supports it.",
                source_urls=[],
            )
        ],
    )
    monkeypatch.setattr(manager, "_write_report", AsyncMock(return_value=report))
    monkeypatch.setattr(manager, "_verify_report", AsyncMock(return_value=rejected))
    monkeypatch.setattr(manager, "_revise_report", AsyncMock(return_value=report))

    with pytest.raises(RuntimeError, match="failed evidence verification after one revision"):
        await manager._produce_verified_report("query", [], "2026-07-11")


def test_financial_report_input_includes_cutoff_and_evidence() -> None:
    manager = object.__new__(FinancialResearchManager)
    evidence = FinancialSearchEvidence(
        query="company annual report",
        reason="Ground annual metrics",
        summary="Revenue increased.",
        sources=[FinancialSource(title="Annual report", url="https://example.com/report")],
        retrieved_at="2026-07-11",
    )

    payload = json.loads(manager._report_input("Analyze the company", [evidence], "2026-07-11"))

    assert payload == {
        "original_query": "Analyze the company",
        "research_cutoff": "2026-07-11",
        "evidence": [evidence.model_dump(mode="json")],
    }


def test_financial_verification_input_lists_exact_allowed_source_urls() -> None:
    manager = object.__new__(FinancialResearchManager)
    source_url = "https://example.com/report?utm_source=openai"
    evidence = FinancialSearchEvidence(
        query="company annual report",
        reason="Ground annual metrics",
        summary="Revenue increased.",
        sources=[FinancialSource(title="Annual report", url=source_url)],
        retrieved_at="2026-07-11",
    )
    report = FinancialReportData(
        short_summary="Summary",
        markdown_report=f"Revenue increased ([source]({source_url})).",
        follow_up_questions=[],
    )

    payload = json.loads(
        manager._verification_input("Analyze the company", report, [evidence], "2026-07-11")
    )

    assert payload["allowed_source_urls"] == [source_url]
    assert payload["report"] == report.model_dump(mode="json")
    assert payload["evidence"] == [evidence.model_dump(mode="json")]


def test_sandbox_basic_direct_run_imports_external_docker_sdk(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sdk_dir = tmp_path / "sdk"
    docker_package = sdk_dir / "docker"
    docker_package.mkdir(parents=True)
    docker_package.joinpath("__init__.py").write_text(
        "def from_env():\n    return 'external docker sdk'\n"
    )

    script_dir = Path("examples/sandbox").resolve()
    monkeypatch.setattr(sys, "path", [str(script_dir), str(sdk_dir)])
    for module_name in list(sys.modules):
        if module_name == "docker" or module_name.startswith("docker."):
            monkeypatch.delitem(sys.modules, module_name, raising=False)

    docker_from_env = _import_docker_from_env()

    assert docker_from_env() == "external docker sdk"
    assert sys.path == [str(script_dir), str(sdk_dir)]


@dataclass
class OutlineCheckerOutput:
    good_quality: bool
    is_scifi: bool


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auto_mode", "rounds", "approved"),
    [(False, 1, True), (False, 2, True), (False, 5, True), (False, 5, False), (True, 3, False)],
)
async def test_llm_as_judge_loop_handles_dataclass_feedback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    auto_mode: bool,
    rounds: int,
    approved: bool,
) -> None:
    outline_model = ScriptedModel()
    judge_model = ScriptedModel()
    for number in range(1, rounds + 1):
        outline_model.enqueue([get_text_message(f"Outline v{number}")])
        score = "needs_improvement" if number == 1 else "fail"
        if approved and number == rounds:
            score = "pass"
        feedback = {"score": score, "feedback": f"Revise draft {number}"}
        judge_model.enqueue([get_final_output_message(json.dumps({"response": feedback}))])

    monkeypatch.setattr(llm_as_a_judge.story_outline_generator, "model", outline_model)
    monkeypatch.setattr(llm_as_a_judge.evaluator, "model", judge_model)
    monkeypatch.setenv("EXAMPLES_INTERACTIVE_MODE", "auto" if auto_mode else "manual")
    monkeypatch.setattr("builtins.input", lambda _: "Tell me a space story")
    await llm_as_a_judge.main()

    outline_model.assert_complete()
    judge_model.assert_complete()
    for number, call in enumerate(judge_model.calls, start=1):
        assert call.input[-1] == get_text_message(f"Outline v{number}").model_dump(
            exclude_unset=True
        )
    for number, call in enumerate(outline_model.calls[1:], start=1):
        assert call.input[-1] == {"role": "user", "content": f"Feedback: Revise draft {number}"}
    output = capsys.readouterr().out
    assert output.count("Re-running with feedback") == rounds - 1
    if approved:
        assert f"Final story outline: Outline v{rounds}" in output
        assert "not approved" not in output
    else:
        assert "Final story outline:" not in output
        assert f"No outline passed after {rounds} rounds." in output
        assert f"Last draft (not approved): Outline v{rounds}" in output


@pytest.mark.asyncio
async def test_parallel_translation_flow_reuses_runner_outputs() -> None:
    """Covers the parallelization example by feeding multiple translations into a picker agent."""
    translation_model = ScriptedModel()
    translation_model.extend(
        [
            [get_text_message("Uno")],
            [get_text_message("Dos")],
            [get_text_message("Tres")],
        ]
    )
    spanish_agent = Agent(name="spanish_agent", model=translation_model)

    picker_model = ScriptedModel()
    picker_model.enqueue([get_text_message("Pick: Dos")])
    picker_agent = Agent(name="picker", model=picker_model)

    translations: list[str] = []
    for _ in range(3):
        result = await Runner.run(spanish_agent, input="Hello")
        translations.append(ItemHelpers.text_message_outputs(result.new_items))

    combined = "\n\n".join(translations)
    picker_result = await Runner.run(
        picker_agent,
        input=f"Input: Hello\n\nTranslations:\n{combined}",
    )

    assert translations == ["Uno", "Dos", "Tres"]
    assert picker_result.final_output == "Pick: Dos"
    assert picker_model.calls[-1].input == [
        {"content": f"Input: Hello\n\nTranslations:\n{combined}", "role": "user"}
    ]


@pytest.mark.asyncio
async def test_deterministic_story_flow_stops_when_checker_blocks() -> None:
    """Mimics deterministic flow: stop early when quality gate fails."""
    outline_model = ScriptedModel()
    outline_model.enqueue([get_text_message("Outline v1")])
    checker_model = ScriptedModel()
    checker_model.enqueue(
        [
            get_final_output_message(
                json.dumps({"response": {"good_quality": False, "is_scifi": True}})
            )
        ]
    )
    story_model = ScriptedModel()
    story_model.enqueue(RuntimeError("story should not run"))

    outline_agent = Agent(name="outline", model=outline_model)
    checker_agent = Agent(
        name="checker",
        model=checker_model,
        output_type=OutlineCheckerOutput,
    )
    story_agent = Agent(name="story", model=story_model)

    inputs: list[TResponseInputItem] = [get_text_input_item("Sci-fi please")]
    outline_result = await Runner.run(outline_agent, inputs)
    inputs = outline_result.to_input_list()

    checker_result = await Runner.run(checker_agent, inputs)
    decision = checker_result.final_output

    assert isinstance(decision, OutlineCheckerOutput)
    assert decision.good_quality is False
    assert decision.is_scifi is True
    if decision.good_quality and decision.is_scifi:
        await Runner.run(story_agent, outline_result.final_output)
    assert not story_model.calls, "story agent should never be invoked when gated"


@pytest.mark.asyncio
async def test_deterministic_story_flow_runs_story_on_pass() -> None:
    """Mimics deterministic flow: run full path when checker approves."""
    outline_model = ScriptedModel()
    outline_model.enqueue([get_text_message("Outline ready")])
    checker_model = ScriptedModel()
    checker_model.enqueue(
        [
            get_final_output_message(
                json.dumps({"response": {"good_quality": True, "is_scifi": True}})
            )
        ]
    )
    story_model = ScriptedModel()
    story_model.enqueue([get_text_message("Final story")])

    outline_agent = Agent(name="outline", model=outline_model)
    checker_agent = Agent(
        name="checker",
        model=checker_model,
        output_type=OutlineCheckerOutput,
    )
    story_agent = Agent(name="story", model=story_model)

    inputs: list[TResponseInputItem] = [get_text_input_item("Sci-fi please")]
    outline_result = await Runner.run(outline_agent, inputs)
    inputs = outline_result.to_input_list()

    checker_result = await Runner.run(checker_agent, inputs)
    decision = checker_result.final_output
    assert isinstance(decision, OutlineCheckerOutput)
    assert decision.good_quality is True
    assert decision.is_scifi is True

    story_result = await Runner.run(story_agent, outline_result.final_output)
    assert story_result.final_output == "Final story"
    assert story_model.calls[-1].input == [{"content": "Outline ready", "role": "user"}]


@pytest.mark.asyncio
async def test_routing_stream_emits_text_and_updates_inputs() -> None:
    """Mimics routing example stream: text deltas flow through and input history updates."""
    model = ScriptedModel()
    model.enqueue([get_text_message("Bonjour")])
    triage_agent = Agent(name="triage_agent", model=model)

    streamed = Runner.run_streamed(triage_agent, input="Salut")

    deltas: list[str] = []
    async for event in streamed.stream_events():
        if isinstance(event, RawResponsesStreamEvent) and isinstance(
            event.data, ResponseTextDeltaEvent
        ):
            deltas.append(event.data.delta)

    assert "".join(deltas) == "Bonjour"
    assert streamed.final_output == "Bonjour"
    assert len(streamed.new_items) == 1
    input_list = streamed.to_input_list()
    assert len(input_list) == 2
    assert input_list[0] == {"content": "Salut", "role": "user"}
    assistant_item = input_list[1]
    assert isinstance(assistant_item, dict)
    assert assistant_item.get("role") == "assistant"
    assert assistant_item.get("type") == "message"
    content: Any = assistant_item.get("content")
    assert isinstance(content, list)
    first_content = content[0]
    assert isinstance(first_content, dict)
    assert first_content.get("text") == "Bonjour"


class MathHomeworkOutput(BaseModel):
    reasoning: str
    is_math_homework: bool


@pytest.mark.asyncio
async def test_input_guardrail_agent_trips_and_returns_info() -> None:
    """Mimics math guardrail example: guardrail agent runs and trips before main agent completes."""
    guardrail_model = ScriptedModel()
    guardrail_model.enqueue(
        [
            get_final_output_message(
                json.dumps({"reasoning": "math detected", "is_math_homework": True})
            )
        ]
    )
    guardrail_agent = Agent(name="guardrail", model=guardrail_model, output_type=MathHomeworkOutput)

    @input_guardrail
    async def math_guardrail(
        context: RunContextWrapper[None], agent: Agent, input: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        result = await Runner.run(guardrail_agent, input, context=context.context)
        output = result.final_output_as(MathHomeworkOutput)
        return GuardrailFunctionOutput(
            output_info=output, tripwire_triggered=output.is_math_homework
        )

    main_model = ScriptedModel()
    main_model.enqueue([get_text_message("Should not run")])
    main_agent = Agent(name="main", model=main_model, input_guardrails=[math_guardrail])

    with pytest.raises(InputGuardrailTripwireTriggered) as excinfo:
        await Runner.run(main_agent, "Solve 2x+5=11")

    guardrail_result = excinfo.value.guardrail_result
    assert isinstance(guardrail_result.output.output_info, MathHomeworkOutput)
    assert guardrail_result.output.output_info.is_math_homework is True
    assert guardrail_result.output.output_info.reasoning == "math detected"


class MessageOutput(BaseModel):
    reasoning: str
    response: str
    user_name: str | None


@pytest.mark.asyncio
async def test_output_guardrail_blocks_sensitive_data() -> None:
    """Mimics sensitive data guardrail example: trips when phone number is present."""

    @output_guardrail
    async def sensitive_data_check(
        context: RunContextWrapper, agent: Agent, output: MessageOutput
    ) -> GuardrailFunctionOutput:
        contains_phone = "650" in output.response or "650" in output.reasoning
        return GuardrailFunctionOutput(
            output_info={"contains_phone": contains_phone},
            tripwire_triggered=contains_phone,
        )

    model = ScriptedModel()
    model.enqueue(
        [
            get_final_output_message(
                json.dumps(
                    {
                        "reasoning": "User shared phone 650-123-4567",
                        "response": "Thanks!",
                        "user_name": None,
                    }
                )
            )
        ]
    )
    agent = Agent(
        name="Assistant",
        model=model,
        output_type=MessageOutput,
        output_guardrails=[sensitive_data_check],
    )

    with pytest.raises(OutputGuardrailTripwireTriggered) as excinfo:
        await Runner.run(agent, "My phone number is 650-123-4567.")

    guardrail_output = excinfo.value.guardrail_result.output.output_info
    assert isinstance(guardrail_output, dict)
    assert guardrail_output["contains_phone"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [True, False])
async def test_streaming_guardrails_check_each_interval_and_only_unchecked_tail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], blocked: bool
) -> None:
    from examples.agent_patterns import streaming_guardrails as demo

    model = ScriptedModel()
    chunks = ["a" * 300, "b" * 300, "tail"]
    model.enqueue([get_text_message(chunk) for chunk in chunks])
    monkeypatch.setattr(demo.agent, "model", model)
    checks: list[str] = []

    async def check(text: str) -> demo.GuardrailOutput:
        checks.append(text)
        return demo.GuardrailOutput(
            reasoning="readability", is_readable_by_ten_year_old=not (blocked and len(checks) == 2)
        )

    monkeypatch.setattr(demo, "check_guardrail", check)
    await demo.main()
    output = capsys.readouterr().out
    expected = [chunks[0], "".join(chunks[:2])]
    if not blocked:
        expected.append("".join(chunks))
    assert checks == expected
    assert output.count("Guardrail triggered") == int(blocked)
    assert ("tail" in output) == (not blocked)


@pytest.mark.asyncio
@pytest.mark.parametrize("producer_fails", [False, True])
async def test_streaming_guardrail_failure_stops_active_producer(
    monkeypatch: pytest.MonkeyPatch,
    producer_fails: bool,
) -> None:
    from examples.agent_patterns import streaming_guardrails as demo

    stopped = asyncio.Event()
    checking = asyncio.Event()

    async def stream(_: ModelCall) -> AsyncIterator[ResponseTextDeltaEvent]:
        try:
            yield ResponseTextDeltaEvent(
                type="response.output_text.delta",
                delta="a" * 300,
                item_id="msg_test",
                output_index=0,
                content_index=0,
                sequence_number=0,
                logprobs=[],
            )
            await checking.wait()
            if producer_fails:
                raise ValueError("producer failed")
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(demo.agent, "model", ScriptedModel([ModelStep.stream(stream)]))

    async def check(text: str) -> demo.GuardrailOutput:
        checking.set()
        if producer_fails:
            await asyncio.Event().wait()
        raise RuntimeError("checker failed")

    monkeypatch.setattr(demo, "check_guardrail", check)
    if producer_fails:
        consumer = asyncio.create_task(demo.main())
        try:
            await asyncio.wait_for(stopped.wait(), timeout=5)
        finally:
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consumer
    else:
        with pytest.raises(RuntimeError, match="checker failed"):
            await asyncio.wait_for(demo.main(), timeout=5)
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_streaming_guardrail_style_cancel_after_threshold() -> None:
    """Mimics streaming guardrail example: stop streaming once threshold is reached."""
    model = ScriptedModel()
    model.enqueue(
        [
            get_text_message("Chunk1 "),
            get_text_message("Chunk2 "),
            get_text_message("Chunk3"),
        ]
    )
    agent = Agent(name="talkative", model=model)

    streamed = Runner.run_streamed(agent, input="Start")

    deltas: list[str] = []
    async for event in streamed.stream_events():
        if isinstance(event, RawResponsesStreamEvent) and isinstance(
            event.data, ResponseTextDeltaEvent
        ):
            deltas.append(event.data.delta)
            if len("".join(deltas)) >= len("Chunk1 Chunk2 "):
                streamed.cancel(mode="immediate")

    collected = "".join(deltas)
    assert "Chunk1" in collected
    assert "Chunk3" not in collected
    assert streamed.final_output is None
    assert streamed.is_complete is True


@pytest.mark.asyncio
async def test_streaming_cancel_after_turn_allows_turn_completion() -> None:
    """Ensure cancel(after_turn) lets the current turn finish and final_output is populated."""
    model = ScriptedModel()
    model.enqueue([get_text_message("Hello"), get_text_message("World")])
    agent = Agent(name="talkative", model=model)

    streamed = Runner.run_streamed(agent, input="Hi")

    deltas: list[str] = []
    async for event in streamed.stream_events():
        if isinstance(event, RawResponsesStreamEvent) and isinstance(
            event.data, ResponseTextDeltaEvent
        ):
            deltas.append(event.data.delta)
            streamed.cancel(mode="after_turn")

    assert "".join(deltas).startswith("Hello")
    assert streamed.final_output == "World"
    assert streamed.is_complete is True
    assert len(streamed.new_items) == 2


@pytest.mark.asyncio
async def test_streaming_handoff_emits_agent_updated_event() -> None:
    """Mimics routing handoff stream: emits AgentUpdatedStreamEvent and switches agent."""
    delegate_model = ScriptedModel()
    delegate_model.enqueue([get_text_message("delegate reply")])
    delegate_agent = Agent(name="delegate", model=delegate_model)

    triage_model = ScriptedModel()
    triage_model.enqueue(
        [
            get_text_message("triage summary"),
            get_handoff_tool_call(delegate_agent),
        ]
    )
    triage_agent = Agent(name="triage", model=triage_model, handoffs=[delegate_agent])

    streamed = Runner.run_streamed(triage_agent, input="Help me")

    agent_updates: list[AgentUpdatedStreamEvent] = []
    async for event in streamed.stream_events():
        if isinstance(event, AgentUpdatedStreamEvent):
            agent_updates.append(event)

    assert streamed.final_output == "delegate reply"
    assert streamed.last_agent == delegate_agent
    assert len(agent_updates) >= 1
    assert any(update.new_agent == delegate_agent for update in agent_updates)


@pytest.mark.asyncio
async def test_agent_as_tool_streaming_example_collects_events() -> None:
    """Mimics agents_as_tools_streaming example: on_stream receives nested streaming events."""
    billing_agent = Agent(name="billing")

    received: list[AgentToolStreamEvent] = []

    async def on_stream(event: AgentToolStreamEvent) -> None:
        received.append(event)

    billing_tool = billing_agent.as_tool(
        tool_name="billing_agent",
        tool_description="Answer billing questions",
        on_stream=on_stream,
    )

    async def fake_invoke(ctx, input: str) -> str:
        event_payload: AgentToolStreamEvent = {
            "event": RawResponsesStreamEvent(data=cast(Any, {"type": "output_text_delta"})),
            "agent": billing_agent,
            "tool_call": ctx.tool_call,
        }
        await on_stream(event_payload)
        return "Billing: $100"

    billing_tool.on_invoke_tool = fake_invoke

    main_model = ScriptedModel()
    main_model.extend(
        [
            [get_function_tool_call("billing_agent", json.dumps({"input": "Need bill"}))],
            [get_text_message("Final answer")],
        ]
    )

    main_agent = Agent(
        name="support",
        model=main_model,
        tools=[billing_tool],
        model_settings=ModelSettings(tool_choice="required"),
    )

    result = await Runner.run(main_agent, "How much is my bill?")

    assert result.final_output == "Final answer"
    assert received, "on_stream should capture nested streaming events"
    assert all(event["agent"] == billing_agent for event in received)
    assert all(
        event["tool_call"] and event["tool_call"].name == "billing_agent" for event in received
    )


_PRICING = "review_pricing_packet"
_ROLLOUT = "review_rollout_risk"
_DISCOUNT = "get_discount_approval_rule"
_PRICING_REVIEW = {
    "requested_discount_percent": 15,
    "requested_term_months": 24,
    "pricing_risk": "medium",
    "summary": "Discount ask is above target band.",
    "recommended_next_step": "Request approval.",
    "evidence_files": ["pricing_summary.md", "commercial_notes.md"],
}
_ROLLOUT_REVIEW = {
    "rollout_risk": "medium",
    "summary": "Launch timing is compressed.",
    "blockers": ["Regional admin training is incomplete.", "SSO migration lands in week 2."],
    "recommended_next_step": "Require a phased rollout plan.",
    "evidence_files": ["rollout_plan.md", "support_history.md"],
}


@pytest.fixture
def renewal_clients(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Mock, Mock]:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    clients = (Mock(spec=renewal.UnixLocalSandboxClient), Mock(spec=renewal.UnixLocalSandboxClient))
    for client in clients:
        # The runner deletes client-owned sessions through the public session wrapper.
        session = SandboxSession(scripted_sandbox_session())
        client.serialize_session_state.return_value = {}
        client.create.return_value = session
        monkeypatch.setattr(session, "stop", AsyncMock(wraps=session.stop))
        monkeypatch.setattr(session, "shutdown", AsyncMock(wraps=session.shutdown))
    monkeypatch.setattr(renewal, "UnixLocalSandboxClient", Mock(side_effect=clients))
    return clients


def _assert_renewal_cleanup(client: Mock) -> None:
    client.create.assert_awaited_once()
    session = client.create.return_value
    session.stop.assert_awaited_once()
    session.shutdown.assert_awaited_once()
    client.delete.assert_awaited_once_with(session)


def _review_call(name: str) -> ResponseOutputItem:
    return get_function_tool_call(name, '{"input":"Review this packet"}', call_id=name)


def _discount_call() -> ResponseOutputItem:
    return get_function_tool_call(_DISCOUNT, '{"discount_percent":15}', call_id=_DISCOUNT)


@pytest.mark.asyncio
async def test_sandbox_agents_as_tools_example_serializes_structured_reviews(
    renewal_clients: tuple[Mock, Mock], capsys: pytest.CaptureFixture[str]
) -> None:
    model = ScriptedModel(
        [
            [_review_call(_PRICING)],
            [get_final_output_message(json.dumps(_PRICING_REVIEW))],
            [_review_call(_ROLLOUT), _discount_call()],
            [get_final_output_message(json.dumps(_ROLLOUT_REVIEW))],
            [get_text_message("Recommendation complete")],
        ]
    )
    await renewal.main(model, renewal.DEFAULT_QUESTION)

    model.assert_complete()
    outputs = {
        item["call_id"]: item["output"]
        for item in model.calls[-1].input
        if item.get("type") == "function_call_output"
    }
    assert outputs == {
        _PRICING: json.dumps(_PRICING_REVIEW, sort_keys=True),
        _ROLLOUT: json.dumps(_ROLLOUT_REVIEW, sort_keys=True),
        _DISCOUNT: "Discounts from 11 to 15 percent require regional sales director approval.",
    }
    assert capsys.readouterr().out.splitlines() == [
        f"[tools used] {_PRICING}, {_ROLLOUT}, {_DISCOUNT}",
        "Recommendation complete",
    ]
    for client in renewal_clients:
        _assert_renewal_cleanup(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [_PRICING, _ROLLOUT])
async def test_sandbox_agents_as_tools_stops_on_failed_review(
    failed: str, renewal_clients: tuple[Mock, Mock], capsys: pytest.CaptureFixture[str]
) -> None:
    model = ScriptedModel()
    if failed == _ROLLOUT:
        model.enqueue([_review_call(_PRICING)])
        model.enqueue([get_final_output_message(json.dumps(_PRICING_REVIEW))])
        model.enqueue([_review_call(_ROLLOUT), _discount_call()])
    else:
        model.enqueue([_review_call(_PRICING)])
    model.enqueue(RuntimeError("Private review details"))
    model.enqueue([get_text_message("Incomplete recommendation")])

    with pytest.raises(RuntimeError) as exc:
        await renewal.main(model, renewal.DEFAULT_QUESTION)

    assert str(exc.value) == f"Required review failed: {failed}"
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    assert model.remaining_steps == 1
    assert capsys.readouterr() == ("", "")
    pricing, rollout = renewal_clients
    _assert_renewal_cleanup(pricing)
    if failed == _ROLLOUT:
        _assert_renewal_cleanup(rollout)
    else:
        rollout.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_sandbox_agents_as_tools_stops_on_invalid_discount_lookup(
    renewal_clients: tuple[Mock, Mock], capsys: pytest.CaptureFixture[str]
) -> None:
    model = ScriptedModel(
        [
            [_review_call(_PRICING)],
            [get_final_output_message(json.dumps(_PRICING_REVIEW))],
            [_review_call(_ROLLOUT)],
            [get_final_output_message(json.dumps(_ROLLOUT_REVIEW))],
            [get_function_tool_call(_DISCOUNT, "{}", call_id=_DISCOUNT)],
            [get_text_message("Incomplete recommendation")],
        ]
    )

    with pytest.raises(ModelBehaviorError, match=_DISCOUNT):
        await renewal.main(model, renewal.DEFAULT_QUESTION)

    assert model.remaining_steps == 1
    assert capsys.readouterr().out == ""
    for client in renewal_clients:
        _assert_renewal_cleanup(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [_PRICING, _ROLLOUT, _DISCOUNT])
async def test_sandbox_agents_as_tools_rejects_missing_tool(
    missing: str, renewal_clients: tuple[Mock, Mock], capsys: pytest.CaptureFixture[str]
) -> None:
    model = ScriptedModel()
    if missing != _PRICING:
        model.enqueue([_review_call(_PRICING)])
        model.enqueue([get_final_output_message(json.dumps(_PRICING_REVIEW))])
    if missing != _ROLLOUT:
        model.enqueue([_review_call(_ROLLOUT)])
        model.enqueue([get_final_output_message(json.dumps(_ROLLOUT_REVIEW))])
    if missing != _DISCOUNT:
        model.enqueue([_discount_call()])
    model.enqueue([get_text_message("Incomplete recommendation")])

    with pytest.raises(RuntimeError, match=missing):
        await renewal.main(model, renewal.DEFAULT_QUESTION)

    model.assert_complete()
    assert capsys.readouterr().out == ""
    for name, client in zip((_PRICING, _ROLLOUT), renewal_clients, strict=True):
        if name == missing:
            client.create.assert_not_awaited()
        else:
            _assert_renewal_cleanup(client)


def test_docker_runner_formats_tool_calls_without_dumping_run_item() -> None:
    assert (
        _format_tool_call(
            {
                "type": "function_call",
                "name": "read_file",
                "arguments": json.dumps({"path": "README.md"}),
            }
        )
        == '[tool call] read_file: {"path": "README.md"}'
    )

    assert (
        _format_tool_call(
            {
                "type": "shell_call",
                "action": {
                    "commands": ["find . -maxdepth 2 -type f", "cat README.md"],
                },
            }
        )
        == "[tool call] shell: find . -maxdepth 2 -type f; cat README.md"
    )


def test_docker_runner_formats_tool_output_as_readable_block() -> None:
    assert _format_tool_output("$ ls\nREADME.md\nsrc\n") == "[tool output]\n$ ls\nREADME.md\nsrc\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("default", "Done after tool"),
        ("first_tool", "14-20C"),
        ("custom", "Tokyo is Sunny with wind."),
    ],
)
async def test_forcing_tool_use_example(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: Literal["default", "first_tool", "custom"],
    expected: str,
) -> None:
    model = ScriptedModel()
    model.enqueue(
        [
            get_text_message("Checking the weather."),
            get_function_tool_call("get_weather", json.dumps({"city": "Tokyo"})),
        ]
    )
    if mode == "default":
        model.enqueue([get_text_message("Done after tool")])

    real_run = Runner.run

    async def run(agent: Agent, input: str) -> RunResult:
        return await real_run(agent.clone(model=model), input)

    monkeypatch.setattr(Runner, "run", run)
    await forcing_tool_use.main(mode)

    model.assert_complete()
    choices = [call.model_settings.tool_choice for call in model.calls]
    assert choices == (["required", None] if mode == "default" else ["required"])
    assert expected in capsys.readouterr().out.splitlines()[-1]


@pytest.mark.asyncio
async def test_routing_multi_turn_continues_with_handoff_agent() -> None:
    """Mimics routing example multi-turn: first handoff, then continue with delegated agent."""
    delegate_model = ScriptedModel()
    delegate_model.enqueue([get_text_message("Bonjour")])
    delegate_agent = Agent(name="delegate", model=delegate_model)

    triage_model = ScriptedModel()
    triage_model.extend(
        [
            [get_handoff_tool_call(delegate_agent)],
            [get_text_message("handoff completed")],
        ]
    )
    triage_agent = Agent(name="triage", model=triage_model, handoffs=[delegate_agent])

    first_result = await Runner.run(triage_agent, "Help me in French")
    assert first_result.final_output == "Bonjour"
    assert first_result.last_agent == delegate_agent

    # Next user turn continues with delegate.
    delegate_model.enqueue([get_text_message("Encore?")])
    follow_up_input = first_result.to_input_list()
    follow_up_input.append({"role": "user", "content": "Encore!"})

    second_result = await Runner.run(delegate_agent, follow_up_input)
    assert second_result.final_output == "Encore?"
    assert delegate_model.calls[-1].input == follow_up_input


@pytest.mark.asyncio
async def test_agents_as_tools_conditional_enabling_matches_preference() -> None:
    """Mimics agents_as_tools_conditional example: only enabled tools are invoked per preference."""

    class AppContext(BaseModel):
        language_preference: str

    def french_spanish_enabled(ctx: RunContextWrapper[AppContext], _agent: AgentBase) -> bool:
        return ctx.context.language_preference in ["french_spanish", "european"]

    def european_enabled(ctx: RunContextWrapper[AppContext], _agent: AgentBase) -> bool:
        return ctx.context.language_preference == "european"

    scenarios = [
        ("spanish_only", {"respond_spanish"}),
        ("french_spanish", {"respond_spanish", "respond_french"}),
        ("european", {"respond_spanish", "respond_french", "respond_italian"}),
    ]

    for preference, expected_tools in scenarios:
        spanish_model = ScriptedModel()
        spanish_model.enqueue([get_text_message("ES hola")])
        spanish_agent = Agent(name="spanish", model=spanish_model)

        french_model = ScriptedModel()
        french_model.enqueue([get_text_message("FR bonjour")])
        french_agent = Agent(name="french", model=french_model)

        italian_model = ScriptedModel()
        italian_model.enqueue([get_text_message("IT ciao")])
        italian_agent = Agent(name="italian", model=italian_model)

        orchestrator_model = ScriptedModel()
        # Build tool calls only for expected tools to avoid missing-tool errors.
        tool_calls = [
            get_function_tool_call(
                tool_name,
                json.dumps({"input": "Hi"}),
                call_id=f"call_{tool_name}",
            )
            for tool_name in sorted(expected_tools)
        ]
        orchestrator_model.extend([tool_calls, [get_text_message("Done")]])

        context = AppContext(language_preference=preference)

        orchestrator = Agent(
            name="orchestrator",
            model=orchestrator_model,
            tools=[
                spanish_agent.as_tool(
                    tool_name="respond_spanish",
                    tool_description="Spanish",
                    is_enabled=True,
                ),
                french_agent.as_tool(
                    tool_name="respond_french",
                    tool_description="French",
                    is_enabled=french_spanish_enabled,
                ),
                italian_agent.as_tool(
                    tool_name="respond_italian",
                    tool_description="Italian",
                    is_enabled=european_enabled,
                ),
            ],
            model_settings=ModelSettings(tool_choice="required"),
        )

        result = await Runner.run(orchestrator, "Hello", context=context)

        assert result.final_output == "Done"
        assert (
            bool(spanish_model.calls)
            if "respond_spanish" in expected_tools
            else not spanish_model.calls
        )
        assert (
            bool(french_model.calls)
            if "respond_french" in expected_tools
            else not french_model.calls
        )
        assert (
            bool(italian_model.calls)
            if "respond_italian" in expected_tools
            else not italian_model.calls
        )


@pytest.mark.asyncio
async def test_agents_as_tools_orchestrator_runs_multiple_translations() -> None:
    """Orchestrator calls multiple translation agent tools then summarizes."""
    spanish_model = ScriptedModel()
    spanish_model.enqueue([get_text_message("ES hola")])
    spanish_agent = Agent(name="spanish", model=spanish_model)

    french_model = ScriptedModel()
    french_model.enqueue([get_text_message("FR bonjour")])
    french_agent = Agent(name="french", model=french_model)

    orchestrator_model = ScriptedModel()
    orchestrator_model.extend(
        [
            [
                get_function_tool_call(
                    "translate_to_spanish",
                    json.dumps({"input": "Hi"}),
                    call_id="translate_spanish",
                )
            ],
            [
                get_function_tool_call(
                    "translate_to_french",
                    json.dumps({"input": "Hi"}),
                    call_id="translate_french",
                )
            ],
            [get_text_message("Summary complete")],
        ]
    )

    orchestrator = Agent(
        name="orchestrator",
        model=orchestrator_model,
        tools=[
            spanish_agent.as_tool("translate_to_spanish", "Spanish"),
            french_agent.as_tool("translate_to_french", "French"),
        ],
    )

    result = await Runner.run(orchestrator, "Hi")

    assert result.final_output == "Summary complete"
    assert spanish_model.calls[-1].input == [{"content": "Hi", "role": "user"}]
    assert french_model.calls[-1].input == [{"content": "Hi", "role": "user"}]
    assert len(result.raw_responses) == 3


@pytest.mark.asyncio
async def test_agents_as_tools_subagent_cancellation_preserves_parent_final_output() -> None:
    """A cancelled nested subagent should not drop sibling outputs from the parent turn."""

    async def _cancel_tool() -> str:
        raise asyncio.CancelledError("tool-cancelled")

    success_model = ScriptedModel()
    success_model.enqueue([get_text_message("Status: ok")])
    success_agent = Agent(name="status", model=success_model)

    observability_model = ScriptedModel()
    observability_model.enqueue(
        [get_function_tool_call("cancel_tool", "{}", call_id="inner_cancel")]
    )
    observability_model.enqueue([])
    observability_agent = Agent(
        name="observability",
        model=observability_model,
        tools=[function_tool(_cancel_tool, name_override="cancel_tool")],
        model_settings=ModelSettings(tool_choice="required"),
    )

    orchestrator_model = ScriptedModel()
    orchestrator_model.extend(
        [
            [
                get_function_tool_call(
                    "status_agent",
                    json.dumps({"input": "Hi"}),
                    call_id="outer_status",
                ),
                get_function_tool_call(
                    "observability_agent",
                    json.dumps({"input": "Hi"}),
                    call_id="outer_observability",
                ),
            ],
            [get_text_message("Summary complete")],
        ]
    )

    orchestrator = Agent(
        name="orchestrator",
        model=orchestrator_model,
        tools=[
            success_agent.as_tool("status_agent", "Status"),
            observability_agent.as_tool("observability_agent", "Observability"),
        ],
        model_settings=ModelSettings(tool_choice="required"),
    )

    result = await Runner.run(orchestrator, "Hi")

    assert result.final_output == "Summary complete"
    assert len(result.raw_responses) == 2
    assert success_model.calls[-1].input == [{"content": "Hi", "role": "user"}]
    assert bool(observability_model.calls)
    assert observability_model.calls[0].input == [{"content": "Hi", "role": "user"}]

    second_turn_input = cast(list[dict[str, Any]], orchestrator_model.calls[-1].input)
    tool_outputs = [
        item for item in second_turn_input if item.get("type") == "function_call_output"
    ]
    assert len(tool_outputs) == 2
    assert tool_outputs[0] == {
        "call_id": "outer_status",
        "output": "Status: ok",
        "type": "function_call_output",
    }
    assert tool_outputs[1]["call_id"] == "outer_observability"
    assert tool_outputs[1]["type"] == "function_call_output"
    assert tool_outputs[1]["output"].startswith("An error occurred while running the tool.")
    assert tool_outputs[1]["output"] == ("An error occurred while running the tool.")


@pytest.mark.asyncio
async def test_agents_as_tools_streaming_subagent_cancellation_preserves_parent_output() -> None:
    """A streaming nested subagent should retain sibling outputs after cancellation."""

    async def _ok_tool() -> str:
        return "Investigation: ok"

    async def _cancel_tool() -> str:
        raise asyncio.CancelledError("tool-cancelled")

    received_events: list[AgentToolStreamEvent] = []

    async def on_stream(event: AgentToolStreamEvent) -> None:
        received_events.append(event)

    status_model = ScriptedModel()
    status_model.enqueue([get_text_message("Status: ok")])
    status_agent = Agent(name="status", model=status_model)

    observability_model = ScriptedModel()
    observability_model.extend(
        [
            [
                get_function_tool_call("ok_tool", "{}", call_id="inner_ok"),
                get_function_tool_call("cancel_tool", "{}", call_id="inner_cancel"),
            ],
            [get_text_message("Nested summary")],
        ]
    )
    observability_agent = Agent(
        name="observability",
        model=observability_model,
        tools=[
            function_tool(_ok_tool, name_override="ok_tool"),
            function_tool(_cancel_tool, name_override="cancel_tool"),
        ],
        model_settings=ModelSettings(tool_choice="required"),
    )

    orchestrator_model = ScriptedModel()
    orchestrator_model.extend(
        [
            [
                get_function_tool_call(
                    "status_agent",
                    json.dumps({"input": "Hi"}),
                    call_id="outer_status",
                ),
                get_function_tool_call(
                    "observability_agent",
                    json.dumps({"input": "Hi"}),
                    call_id="outer_observability",
                ),
            ],
            [get_text_message("Summary complete")],
        ]
    )

    orchestrator = Agent(
        name="orchestrator",
        model=orchestrator_model,
        tools=[
            status_agent.as_tool("status_agent", "Status"),
            observability_agent.as_tool(
                "observability_agent",
                "Observability",
                on_stream=on_stream,
            ),
        ],
        model_settings=ModelSettings(tool_choice="required"),
    )

    result = await Runner.run(orchestrator, "Hi")

    assert result.final_output == "Summary complete"
    assert len(result.raw_responses) == 2
    assert received_events, "on_stream should confirm the nested streaming path ran"
    assert status_model.calls[-1].input == [{"content": "Hi", "role": "user"}]
    assert bool(observability_model.calls)

    nested_second_turn_input = cast(
        list[dict[str, Any]],
        observability_model.calls[-1].input,
    )
    nested_tool_outputs = [
        item for item in nested_second_turn_input if item.get("type") == "function_call_output"
    ]
    assert nested_tool_outputs == [
        {
            "call_id": "inner_ok",
            "output": "Investigation: ok",
            "type": "function_call_output",
        },
        {
            "call_id": "inner_cancel",
            "output": ("An error occurred while running the tool."),
            "type": "function_call_output",
        },
    ]

    outer_second_turn_input = cast(
        list[dict[str, Any]],
        orchestrator_model.calls[-1].input,
    )
    outer_tool_outputs = [
        item for item in outer_second_turn_input if item.get("type") == "function_call_output"
    ]
    assert outer_tool_outputs == [
        {
            "call_id": "outer_status",
            "output": "Status: ok",
            "type": "function_call_output",
        },
        {
            "call_id": "outer_observability",
            "output": "Nested summary",
            "type": "function_call_output",
        },
    ]


@pytest.mark.asyncio
async def test_agents_as_tools_failure_error_function_none_reraises_cancelled_error() -> None:
    """Explicit None should preserve cancellation semantics for nested agent tools."""

    async def _cancel_tool() -> str:
        raise asyncio.CancelledError("tool-cancelled")

    status_model = ScriptedModel()
    status_model.enqueue([get_text_message("Status: ok")])
    status_agent = Agent(name="status", model=status_model)

    observability_model = ScriptedModel()
    observability_model.enqueue(
        [get_function_tool_call("cancel_tool", "{}", call_id="inner_cancel")]
    )
    observability_agent = Agent(
        name="observability",
        model=observability_model,
        tools=[
            function_tool(_cancel_tool, name_override="cancel_tool", failure_error_function=None)
        ],
        model_settings=ModelSettings(tool_choice="required"),
    )

    orchestrator_model = ScriptedModel()
    orchestrator_model.enqueue(
        [
            get_function_tool_call(
                "status_agent",
                json.dumps({"input": "Hi"}),
                call_id="outer_status",
            ),
            get_function_tool_call(
                "observability_agent",
                json.dumps({"input": "Hi"}),
                call_id="outer_observability",
            ),
        ]
    )

    orchestrator = Agent(
        name="orchestrator",
        model=orchestrator_model,
        tools=[
            status_agent.as_tool("status_agent", "Status"),
            observability_agent.as_tool(
                "observability_agent",
                "Observability",
                failure_error_function=None,
            ),
        ],
        model_settings=ModelSettings(tool_choice="required"),
    )

    with pytest.raises(asyncio.CancelledError):
        await Runner.run(orchestrator, "Hi")


@pytest.mark.asyncio
async def test_customer_service_auto_input_reaches_airline_faq(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from examples.customer_service import main as demo

    def lookup(call: ModelCall) -> ModelStep:
        question = call.input[0]["content"]
        return ModelStep(
            output=[get_function_tool_call("faq_lookup_tool", json.dumps({"question": question}))]
        )

    model = ScriptedModel(
        [
            [get_handoff_tool_call(demo.faq_agent, args="{}")],
            ModelStep.respond(lookup),
            [get_text_message("Here is the baggage policy.")],
        ]
    )
    monkeypatch.setenv("EXAMPLES_INTERACTIVE_MODE", "auto")
    monkeypatch.setattr(demo.triage_agent, "model", model)
    monkeypatch.setattr(demo.faq_agent, "model", model)

    await demo.main()

    output = capsys.readouterr().out
    assert "Handed off from Triage Agent to FAQ Agent" in output
    assert "FAQ Agent: Tool call output: You are allowed to bring one bag" in output


@pytest.mark.skipif(sys.platform == "win32", reason="The healthcare demo uses UnixLocalSandbox.")
@pytest.mark.asyncio
@pytest.mark.parametrize("specialist", ["benefits_review", "sandbox_policy_packet"])
async def test_healthcare_required_specialist_failure_stops_workflow(
    specialist: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from agents.sandbox import SandboxAgent
    from agents.testing import scripted_sandbox_session
    from examples.sandbox.healthcare_support import support_agents, workflow

    context = workflow.build_context(store=workflow.HealthcareSupportDataStore.load())
    client = AsyncMock()
    client.create.return_value = scripted_sandbox_session()
    monkeypatch.setattr(workflow, "UnixLocalSandboxClient", lambda: client)
    monkeypatch.setattr(workflow, "CACHE_ROOT", tmp_path)
    monkeypatch.setattr(workflow, "SESSION_DB_PATH", tmp_path / "sessions.db")

    failure = RuntimeError("Specialist unavailable")
    monkeypatch.setattr(support_agents.benefits_agent, "model", ScriptedModel([failure]))
    policy = SandboxAgent(name="Policy", model=ScriptedModel([failure]), capabilities=[])
    monkeypatch.setattr(workflow, "build_policy_sandbox_agent", lambda **kwargs: policy)
    parent = ScriptedModel([[get_function_tool_call(specialist, '{"input":"Review this case"}')]])
    build = workflow.build_orchestrator

    def orchestrator(**kwargs: Any) -> Agent[Any]:
        return build(**kwargs).clone(model=parent)

    monkeypatch.setattr(workflow, "build_orchestrator", orchestrator)
    with pytest.raises(UserError, match=specialist) as exc_info:
        await workflow.run_healthcare_support_workflow(
            context=context, scenario_id=context.scenario.scenario_id
        )

    assert exc_info.value.__cause__ is failure
    assert len(parent.calls) == 1
    client.delete.assert_awaited_once_with(client.create.return_value)
