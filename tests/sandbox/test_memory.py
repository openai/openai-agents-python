from __future__ import annotations

import asyncio
import io
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, cast, get_type_hints
from unittest.mock import AsyncMock

import httpx2
import pytest
from openai import AsyncOpenAI
from openai.types.responses import ResponseCustomToolCall, ResponseFunctionToolCall
from openai.types.responses.response_function_tool_call import CallerProgram
from openai.types.responses.response_input_item_param import FunctionCallOutput
from openai.types.responses.response_output_item import Program, ProgramOutput
from openai.types.responses.response_output_message import ResponseOutputMessage
from openai.types.responses.response_reasoning_item import ResponseReasoningItem

import agents._debug as _debug
import agents.sandbox.capabilities.memory as memory_module
import agents.sandbox.memory.manager as memory_manager_module
import agents.sandbox.memory.phase_one as phase_one_module
from agents import (
    Agent,
    ModelSettings,
    ModelTracing,
    OpenAIResponsesModel,
    ReasoningItem,
    RunConfig,
    Runner,
    ShellTool,
    SQLiteSession,
    TResponseInputItem,
)
from agents.exceptions import MaxTurnsExceeded, UserError
from agents.items import (
    CompactionItem,
    MessageOutputItem,
    ToolApprovalItem,
    ToolCallItem,
    ToolCallOutputItem,
    TResponseOutputItem,
)
from agents.result import RunResult, RunResultStreaming
from agents.run import _sandbox_memory_input
from agents.run_context import RunContextWrapper
from agents.sandbox import (
    Manifest,
    MemoryGenerateConfig,
    MemoryLayoutConfig,
    MemoryReadConfig,
    SandboxAgent,
    SandboxRunConfig,
    WorkspaceReadNotFoundError,
)
from agents.sandbox.capabilities import Memory
from agents.sandbox.memory.manager import (
    _rollout_file_name_for_rollout_id,
    get_or_create_memory_generation_manager,
)
from agents.sandbox.memory.phase_one import render_phase_one_prompt
from agents.sandbox.memory.phase_two import run_phase_two
from agents.sandbox.memory.prompts import (
    render_memory_consolidation_prompt,
    render_rollout_extraction_prompt,
)
from agents.sandbox.memory.rollouts import (
    RolloutTerminalMetadata,
    build_rollout_payload,
    build_rollout_payload_from_result,
    dump_rollout_json,
)
from agents.sandbox.memory.storage import (
    PhaseTwoInputSelection,
    PhaseTwoSelectionItem,
    SandboxMemoryStorage,
    _updated_at_sort_key,
)
from agents.sandbox.runtime import _stream_memory_input_override
from agents.sandbox.workspace_paths import SandboxWorkspaceScope
from agents.testing import ModelStep, ScriptedModel, scripted_sandbox_session
from agents.tracing import custom_span, get_current_span, get_current_trace, trace
from examples.sandbox import memory_multi_agent_multiturn as memory_example
from tests.model_test_helpers import get_response_obj
from tests.sandbox._filesystem_test_session import FilesystemTestSandboxClient
from tests.test_responses import get_final_output_message, get_text_message
from tests.testing_processor import fetch_ordered_spans, fetch_traces
from tests.utils.hitl import make_shell_call


@dataclass
class _DeclaredProviderModelSettings(ModelSettings):
    provider_field: str | None = None


@dataclass
class _DeclaredProviderMemoryGenerateConfig(MemoryGenerateConfig):
    phase_one_model_settings: _DeclaredProviderModelSettings | None = None
    phase_two_model_settings: _DeclaredProviderModelSettings | None = None


class _DeleteTrackingFilesystemTestSandboxClient(FilesystemTestSandboxClient):
    def __init__(self) -> None:
        super().__init__()
        self.deleted_roots: list[Path] = []

    async def delete(self, session: Any) -> Any:
        self.deleted_roots.append(Path(session.state.manifest.root))
        return await super().delete(session)


def _phase_one_message(
    *,
    slug: str = "task_memory",
    summary: str = "# Task summary\n",
    raw_memory: str = "raw memory entry\n",
) -> Any:
    return get_final_output_message(
        json.dumps(
            {
                "rollout_slug": slug,
                "rollout_summary": summary,
                "raw_memory": raw_memory,
            }
        )
    )


def test_rollout_file_name_for_rollout_id_uses_file_safe_id_directly() -> None:
    assert _rollout_file_name_for_rollout_id("chat-session.2026_04") == "chat-session.2026_04.jsonl"


def test_rollout_file_name_for_rollout_id_rejects_path_like_ids() -> None:
    with pytest.raises(ValueError, match="file-safe ID"):
        _rollout_file_name_for_rollout_id("../chat-session")


def test_rollout_file_name_for_rollout_id_rejects_empty_ids() -> None:
    with pytest.raises(ValueError, match="file-safe ID"):
        _rollout_file_name_for_rollout_id(" ")


def _patch_update_call(call_id: str, path: str, text: str) -> Any:
    diff = "@@\n" + "".join(f"+{line}\n" for line in text.splitlines())
    return ResponseCustomToolCall(
        type="custom_tool_call",
        name="apply_patch",
        call_id=call_id,
        input=json.dumps({"type": "update_file", "path": path, "diff": diff}),
    )


def _memory_config(
    *,
    max_raw_memories_for_consolidation: int = 256,
    extra_prompt: str | None = None,
    layout: MemoryLayoutConfig | None = None,
    read: MemoryReadConfig | None = None,
    phase_one_model: ScriptedModel | None = None,
    phase_two_model: ScriptedModel | None = None,
) -> Memory:
    return Memory(
        layout=layout or MemoryLayoutConfig(),
        read=read,
        generate=MemoryGenerateConfig(
            max_raw_memories_for_consolidation=max_raw_memories_for_consolidation,
            extra_prompt=extra_prompt,
            phase_one_model=phase_one_model or ScriptedModel(steps=[[_phase_one_message()]]),
            phase_two_model=phase_two_model
            or ScriptedModel(
                steps=[
                    [
                        _patch_update_call("memory-md", "memories/MEMORY.md", "memory entry"),
                        _patch_update_call(
                            "memory-summary", "memories/memory_summary.md", "summary entry"
                        ),
                    ]
                ]
            ),
        ),
    )


def _run_config_for_session(session: Any) -> RunConfig:
    return RunConfig(sandbox=SandboxRunConfig(session=session))


def _extract_user_text(scripted_model: ScriptedModel) -> str:
    assert bool(scripted_model.calls)
    return _extract_user_text_from_model_input(scripted_model.calls[0].input)


def _extract_user_text_from_model_input(input_items: str | list[Any]) -> str:
    assert isinstance(input_items, list)
    first_item = cast(dict[str, Any], input_items[0])
    content = first_item["content"]
    if isinstance(content, str):
        return content
    first_content = cast(dict[str, Any], content[0])
    return cast(str, first_content["text"])


def _empty_phase_two_selection() -> PhaseTwoInputSelection:
    return PhaseTwoInputSelection(selected=[], retained_rollout_ids=set(), removed=[])


def _raw_memory_record(
    *,
    rollout_id: str,
    updated_at: str,
    rollout_summary_file: str,
    raw_memory: str,
) -> str:
    return (
        f"rollout_id: {rollout_id}\n"
        f"updated_at: {updated_at}\n"
        f"rollout_path: sessions/{rollout_id}.jsonl\n"
        f"rollout_summary_file: {rollout_summary_file}\n"
        "terminal_state: completed\n\n"
        f"{raw_memory.rstrip()}\n"
    )


async def _cleanup_session(
    client: FilesystemTestSandboxClient,
    session: Any,
    *,
    close: bool = True,
) -> None:
    try:
        if close:
            await session.aclose()
    finally:
        await client.delete(session)


def test_build_rollout_payload_filters_developer_and_noisy_items() -> None:
    agent = Agent(name="test")
    assistant_message = cast(ResponseOutputMessage, get_text_message("assistant"))
    reasoning_item = ReasoningItem(
        agent=agent,
        raw_item=ResponseReasoningItem(id="rs_1", summary=[], type="reasoning"),
    )
    compaction_item = CompactionItem(
        agent=agent,
        raw_item=cast(
            TResponseInputItem,
            {
                "type": "compaction",
                "summary": "compact",
                "encrypted_content": "encrypted",
            },
        ),
    )
    message_item = MessageOutputItem(
        agent=agent,
        raw_item=assistant_message,
    )

    payload = build_rollout_payload(
        input=[
            {"role": "developer", "content": "debug"},
            {"role": "system", "content": "system"},
            {"role": "user", "content": "hello"},
            cast(TResponseInputItem, {"type": "reasoning", "summary": []}),
            cast(
                TResponseInputItem,
                {
                    "type": "compaction",
                    "summary": "compact",
                    "encrypted_content": "encrypted",
                },
            ),
        ],
        new_items=[reasoning_item, compaction_item, message_item],
        final_output="done",
        interruptions=[],
        terminal_metadata=RolloutTerminalMetadata(
            terminal_state="completed",
            has_final_output=True,
        ),
    )

    updated_at = cast(str, payload.pop("updated_at"))
    assert datetime.fromisoformat(updated_at)
    assert list(payload) == ["input", "generated_items", "terminal_metadata", "final_output"]
    assert payload["input"] == [
        {"role": "user", "content": "hello"},
    ]
    assert payload["generated_items"] == [
        assistant_message.model_dump(exclude_unset=True),
    ]
    assert payload["final_output"] == "done"


def test_build_rollout_payload_keeps_programmatic_tool_calling_items() -> None:
    agent = Agent(name="test")
    program = Program(
        id="program_item",
        call_id="call_prog_1",
        code='lookup_inventory(sku="A-1")',
        fingerprint="fingerprint",
        type="program",
    )
    function_call = ResponseFunctionToolCall(
        id="function_item",
        call_id="call_fn_1",
        name="lookup_inventory",
        arguments='{"sku":"A-1"}',
        caller=CallerProgram(type="program", caller_id="call_prog_1"),
        type="function_call",
    )
    function_call_output = cast(
        FunctionCallOutput,
        {
            "type": "function_call_output",
            "call_id": "call_fn_1",
            "output": '{"available_units":42}',
        },
    )
    program_output = ProgramOutput(
        id="program_output_item",
        call_id="call_prog_1",
        result='{"sku":"A-1","available_units":42}',
        status="completed",
        type="program_output",
    )

    payload = build_rollout_payload(
        input="what is in stock?",
        new_items=[
            ToolCallItem(agent=agent, raw_item=program),
            ToolCallItem(agent=agent, raw_item=function_call),
            ToolCallOutputItem(agent=agent, raw_item=function_call_output, output="42"),
            ToolCallOutputItem(agent=agent, raw_item=program_output, output="42"),
        ],
        final_output="done",
        interruptions=[],
        terminal_metadata=RolloutTerminalMetadata(
            terminal_state="completed",
            has_final_output=True,
        ),
    )

    generated_items = payload["generated_items"]
    assert [item["type"] for item in generated_items] == [
        "program",
        "function_call",
        "function_call_output",
        "program_output",
    ]
    # The retained function call points back at the program that issued it, so the program
    # it names has to survive alongside it.
    assert generated_items[1]["caller"] == {"type": "program", "caller_id": "call_prog_1"}
    assert generated_items[0]["call_id"] == "call_prog_1"
    assert generated_items[0]["code"] == 'lookup_inventory(sku="A-1")'
    assert generated_items[3]["call_id"] == "call_prog_1"
    assert generated_items[3]["result"] == '{"sku":"A-1","available_units":42}'


def test_build_rollout_payload_keeps_program_items_from_input() -> None:
    payload = build_rollout_payload(
        input=[
            cast(
                TResponseInputItem,
                {
                    "type": "program",
                    "call_id": "call_prog_1",
                    "code": 'lookup_inventory(sku="A-1")',
                    "fingerprint": "fingerprint",
                },
            ),
            cast(
                TResponseInputItem,
                {
                    "type": "program_output",
                    "call_id": "call_prog_1",
                    "result": '{"available_units":42}',
                    "status": "completed",
                },
            ),
        ],
        new_items=[],
        final_output=None,
        interruptions=[],
        terminal_metadata=RolloutTerminalMetadata(terminal_state="completed"),
    )

    assert [item["type"] for item in payload["input"]] == ["program", "program_output"]


def test_build_rollout_payload_still_drops_hosted_items_outside_the_included_set() -> None:
    """Program items are included because every other call/output pair is; hosted tool calls
    with no output half stay out."""
    payload = build_rollout_payload(
        input=[
            cast(TResponseInputItem, {"type": "file_search_call", "id": "fs_1", "queries": []}),
            cast(TResponseInputItem, {"type": "image_generation_call", "id": "ig_1"}),
            cast(TResponseInputItem, {"type": "program", "call_id": "call_prog_1", "code": "x()"}),
        ],
        new_items=[],
        final_output=None,
        interruptions=[],
        terminal_metadata=RolloutTerminalMetadata(terminal_state="completed"),
    )

    assert [item["type"] for item in payload["input"]] == ["program"]


def test_build_rollout_payload_serializes_model_interruptions_as_dicts() -> None:
    agent = Agent(name="test")
    raw = ResponseFunctionToolCall(
        id="fc_1",
        call_id="call_1",
        name="get_weather",
        arguments='{"city":"Paris"}',
        type="function_call",
    )
    approval = ToolApprovalItem(agent=agent, raw_item=raw)

    payload = build_rollout_payload(
        input="hello",
        new_items=[],
        final_output=None,
        interruptions=[approval],
        terminal_metadata=RolloutTerminalMetadata(terminal_state="interrupted"),
    )

    interruption = payload["interruptions"][0]
    assert isinstance(interruption, dict)
    assert interruption == raw.model_dump(exclude_unset=True)
    assert interruption["type"] == "function_call"
    assert interruption["call_id"] == "call_1"
    assert interruption["name"] == "get_weather"
    assert interruption["arguments"] == '{"city":"Paris"}'


def test_render_phase_one_prompt_truncates_large_rollout_contents() -> None:
    payload = {
        "input": [{"role": "user", "content": f"start{'a' * 700_000}middle{'z' * 700_000}end"}],
        "generated_items": [],
        "terminal_metadata": {"terminal_state": "completed", "has_final_output": False},
    }

    prompt = render_phase_one_prompt(rollout_contents=dump_rollout_json(payload))

    assert "start" in prompt
    assert "end" in prompt
    assert "middle" not in prompt
    assert "tokens truncated" in prompt
    assert "rollout content omitted" in prompt
    assert "Do not assume the rendered rollout below is complete" in prompt


def test_sandbox_memory_input_preserves_empty_session_delta() -> None:
    assert (
        _sandbox_memory_input(
            memory_input_items_for_persistence=[],
            original_user_input=[{"content": "old turn", "role": "user"}],
            original_input=[{"content": "old turn", "role": "user"}],
        )
        == []
    )


def test_sandbox_memory_input_uses_saved_session_delta_after_persistence() -> None:
    assert _sandbox_memory_input(
        memory_input_items_for_persistence=[{"content": "current turn", "role": "user"}],
        original_user_input=[{"content": "old turn", "role": "user"}],
        original_input=[{"content": "old turn", "role": "user"}],
    ) == [{"content": "current turn", "role": "user"}]


def test_streaming_memory_payload_preserves_empty_input_override() -> None:
    agent = Agent(name="test")
    result = RunResultStreaming(
        input=[{"content": "old turn", "role": "user"}],
        new_items=[],
        raw_responses=[],
        final_output="done",
        input_guardrail_results=[],
        output_guardrail_results=[],
        tool_input_guardrail_results=[],
        tool_output_guardrail_results=[],
        context_wrapper=RunContextWrapper(context=None),
        current_agent=agent,
        current_turn=0,
        max_turns=1,
        _current_agent_output_schema=None,
        trace=None,
        is_complete=True,
    )

    assert result._original_input_for_persistence is None
    result._original_input_for_persistence = []

    assert _stream_memory_input_override(result) == []
    payload = build_rollout_payload_from_result(
        result,
        input_override=_stream_memory_input_override(result),
    )

    assert payload["input"] == []


@pytest.mark.parametrize(
    ("conversation_id", "previous_response_id", "auto_previous_response_id"),
    [
        ("conversation-123", None, False),
        (None, "resp_123", False),
        (None, None, True),
    ],
)
def test_streaming_memory_payload_uses_result_input_for_server_managed_conversation(
    conversation_id: str | None,
    previous_response_id: str | None,
    auto_previous_response_id: bool,
) -> None:
    agent = Agent(name="test")
    result = RunResultStreaming(
        input=[{"content": "current turn", "role": "user"}],
        new_items=[],
        raw_responses=[],
        final_output="done",
        input_guardrail_results=[],
        output_guardrail_results=[],
        tool_input_guardrail_results=[],
        tool_output_guardrail_results=[],
        context_wrapper=RunContextWrapper(context=None),
        current_agent=agent,
        current_turn=0,
        max_turns=1,
        _current_agent_output_schema=None,
        trace=None,
        is_complete=True,
    )
    result._conversation_id = conversation_id
    result._previous_response_id = previous_response_id
    result._auto_previous_response_id = auto_previous_response_id
    result._original_input_for_persistence = []

    assert _stream_memory_input_override(result) is None
    payload = build_rollout_payload_from_result(
        result,
        input_override=_stream_memory_input_override(result),
    )

    assert payload["input"] == [{"content": "current turn", "role": "user"}]


def test_render_memory_prompts_omit_extra_prompt_section_by_default() -> None:
    rollout_prompt = render_rollout_extraction_prompt()
    consolidation_prompt = render_memory_consolidation_prompt(
        memory_root="memory",
        selection=_empty_phase_two_selection(),
    )

    assert "{{ extra_prompt_section }}" not in rollout_prompt
    assert "{{ extra_prompt_section }}" not in consolidation_prompt
    assert "DEVELOPER-SPECIFIC EXTRA GUIDANCE" not in rollout_prompt
    assert "DEVELOPER-SPECIFIC EXTRA GUIDANCE" not in consolidation_prompt


def test_render_memory_prompts_include_extra_prompt_section() -> None:
    rollout_prompt = render_rollout_extraction_prompt(extra_prompt="Focus on user preferences.")
    consolidation_prompt = render_memory_consolidation_prompt(
        memory_root="memory",
        selection=_empty_phase_two_selection(),
        extra_prompt="Focus on user preferences.",
    )

    assert "DEVELOPER-SPECIFIC EXTRA GUIDANCE" in rollout_prompt
    assert "Focus on user preferences." in rollout_prompt
    assert "DEVELOPER-SPECIFIC EXTRA GUIDANCE" in consolidation_prompt
    assert "Focus on user preferences." in consolidation_prompt


def test_render_memory_consolidation_prompt_lists_removed_rollouts() -> None:
    selection = PhaseTwoInputSelection(
        selected=[],
        retained_rollout_ids=set(),
        removed=[
            PhaseTwoSelectionItem(
                rollout_id="old-rollout",
                updated_at="",
                rollout_path="sessions/old-rollout.jsonl",
                rollout_summary_file="memories/rollout_summaries/old.md",
                terminal_state="completed",
            )
        ],
    )

    prompt = render_memory_consolidation_prompt(memory_root="memory", selection=selection)

    assert "- removed from the last successful Phase 2 run: 1" in prompt
    assert "rollout_id=old-rollout" in prompt
    assert "updated_at=unknown" in prompt


def test_updated_at_sort_key_places_unknown_timestamps_last() -> None:
    assert _updated_at_sort_key("updated_at: 2025-03-01T00:00:00Z\n") > _updated_at_sort_key(
        "updated_at: unknown\n"
    )
    assert _updated_at_sort_key("updated_at: unknown\n") == _updated_at_sort_key("updated_at:\n")
    assert _updated_at_sort_key("updated_at: unknown\n") == _updated_at_sort_key("no metadata\n")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("older_timestamp", "newer_timestamp"),
    [
        pytest.param("2025-03-01T00:00:00Z", "2025-03-02T00:00:00Z", id="utc"),
        pytest.param("2026-11-17T03:30:00+00:00", "2026-11-16T23:30:00-05:00", id="mixed-offsets"),
        pytest.param("2026-11-17T03:30:00.1Z", "2026-11-16T23:30:00.1-05:00", id="tenths"),
        pytest.param("2026-11-17T03:30:00+0000", "2026-11-16T23:30:00-0500", id="compact-offsets"),
        pytest.param(
            "2026-11-17T03:30:00.123456001Z",
            "2026-11-17T03:30:00.123456002Z",
            id="nanoseconds",
        ),
    ],
)
async def test_phase_two_selection_tracks_added_retained_and_removed_rollouts(
    older_timestamp: str, newer_timestamp: str
) -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())

    try:
        storage = SandboxMemoryStorage(session=session, layout=MemoryLayoutConfig())
        await storage.ensure_layout()
        old_item = PhaseTwoSelectionItem(
            rollout_id="old-rollout",
            updated_at=older_timestamp,
            rollout_path="sessions/old-rollout.jsonl",
            rollout_summary_file="rollout_summaries/old-rollout.md",
            terminal_state="completed",
        )
        await storage.write_text(
            storage.raw_memories_dir / "old-rollout.md",
            _raw_memory_record(
                rollout_id=old_item.rollout_id,
                updated_at=old_item.updated_at,
                rollout_summary_file=old_item.rollout_summary_file,
                raw_memory="old raw",
            ),
        )
        await storage.write_text(
            storage.raw_memories_dir / "new-rollout.md",
            _raw_memory_record(
                rollout_id="new-rollout",
                updated_at=newer_timestamp,
                rollout_summary_file="rollout_summaries/new-rollout.md",
                raw_memory="new raw",
            ),
        )
        await storage.write_phase_two_selection(selected_items=[old_item])

        selection = await storage.build_phase_two_input_selection(
            max_raw_memories_for_consolidation=1
        )

        assert [item.rollout_id for item in selection.selected] == ["new-rollout"]
        assert selection.retained_rollout_ids == set()
        assert [item.rollout_id for item in selection.removed] == ["old-rollout"]
    finally:
        await _cleanup_session(client, session)


@pytest.mark.asyncio
@pytest.mark.parametrize("echo", [False, True])
async def test_memory_omits_echoed_thinking_from_provider_failures(echo: bool) -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    phase_one_model = ScriptedModel(steps=[[_phase_one_message()]])
    message = "Invalid input"
    if echo:
        message += ' Received Messages=[{"thinking_blocks":[{"signature":"PRIVATE_SIG"}]}]'
    error = ValueError(message)
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel(steps=[error]),
        capabilities=[_memory_config(phase_one_model=phase_one_model)],
    )

    closed = False
    try:
        with pytest.raises(ValueError) as caught:
            await Runner.run(agent, "hello", run_config=_run_config_for_session(session))
        assert caught.value is error
        root = Path(session.state.manifest.root)
        (rollout,) = (root / "sessions").glob("*.jsonl")
        contents = rollout.read_text()
        metadata = json.loads(contents)["terminal_metadata"]
        assert metadata["terminal_state"] == "failed"
        assert metadata["exception_type"] == "ValueError"
        assert metadata["exception_message"] == (None if echo else message)
        assert "PRIVATE_SIG" not in contents

        await session.aclose()
        closed = True
        prompt = _extract_user_text(phase_one_model)
        assert "ValueError" in prompt
        assert "PRIVATE_SIG" not in prompt
    finally:
        await _cleanup_session(client, session, close=not closed)


@pytest.mark.asyncio
async def test_runner_memory_generation_sanitizes_and_truncates_phase_one_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(phase_one_module, "_PHASE_ONE_ROLLOUT_TOKEN_LIMIT", 1000)
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    phase_one_model = ScriptedModel(steps=[[_phase_one_message()]])
    memory = _memory_config(phase_one_model=phase_one_model)
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel(
            steps=[
                [
                    ResponseReasoningItem(id="rs_1", summary=[], type="reasoning"),
                    cast(
                        TResponseOutputItem,
                        {
                            "id": "compaction_1",
                            "type": "compaction",
                            "summary": "compacted-so-far",
                            "encrypted_content": "encrypted",
                        },
                    ),
                    get_text_message("done"),
                ]
            ]
        ),
        instructions="Worker.",
        capabilities=[memory],
    )

    closed = False
    try:
        result = await Runner.run(
            agent,
            [
                {"role": "developer", "content": "developer debug"},
                {"role": "system", "content": "system note"},
                {"role": "user", "content": f"start{'a' * 20_000}middle{'z' * 20_000}end"},
                cast(TResponseInputItem, {"type": "reasoning", "summary": []}),
                cast(
                    TResponseInputItem,
                    {
                        "type": "compaction",
                        "summary": "input-compact",
                        "encrypted_content": "encrypted",
                    },
                ),
            ],
            run_config=_run_config_for_session(session),
        )

        assert result.final_output == "done"
        assert not phase_one_model.calls

        await session.aclose()
        closed = True

        prompt = _extract_user_text(phase_one_model)
        assert "developer debug" not in prompt
        assert "system note" not in prompt
        assert "reasoning" not in prompt
        assert "encrypted_content" not in prompt
        assert "input-compact" not in prompt
        assert "compacted-so-far" not in prompt
        assert "start" in prompt
        assert "middle" not in prompt
        assert "end" in prompt
        assert "tokens truncated" in prompt
        assert "rollout content omitted" in prompt
    finally:
        await _cleanup_session(client, session, close=not closed)


@pytest.mark.asyncio
async def test_sandbox_agent_without_memory_capability_skips_memory_generation() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel(steps=[[get_final_output_message("done")]]),
        instructions="Worker.",
    )

    try:
        result = await Runner.run(
            agent,
            "hello",
            run_config=_run_config_for_session(session),
        )

        root = Path(session.state.manifest.root)
        assert result.final_output == "done"
        assert not (root / "sessions").exists()
        assert not (root / "memories").exists()
    finally:
        await _cleanup_session(client, session)


@pytest.mark.asyncio
async def test_memory_capability_reads_text_and_binary_summaries() -> None:
    summary = "  café  "
    text = io.StringIO(summary)
    binary = io.BytesIO(summary.encode())
    session = scripted_sandbox_session(
        [
            {"method": "read", "responder": lambda _call: text},
            {"method": "read", "responder": lambda _call: binary},
        ]
    )
    capability = Memory(generate=None)
    capability.bind(session)

    text_instructions = await capability.instructions(session.state.manifest)
    binary_instructions = await capability.instructions(session.state.manifest)

    assert text_instructions is not None
    assert "café" in text_instructions
    assert text_instructions == binary_instructions
    assert text.closed
    assert binary.closed


@pytest.mark.asyncio
async def test_memory_capability_returns_none_without_memory_summary() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    capability = Memory(generate=None)

    try:
        async with session:
            capability.bind(session)

            assert await capability.instructions(session.state.manifest) is None

            await session.mkdir("memories", parents=True)
            await session.write(
                Path("memories/memory_summary.md"),
                io.BytesIO(b""),
            )

            assert await capability.instructions(session.state.manifest) is None
    finally:
        await client.delete(session)


@pytest.mark.parametrize(
    ("memories_dir", "match"),
    [
        ("/memory", "memories_dir must be relative"),
        ("../memory", "memories_dir must not escape root"),
        ("", "memories_dir must be non-empty"),
        (".", "memories_dir must be non-empty"),
    ],
)
def test_memory_capability_rejects_invalid_memories_dir(
    memories_dir: str,
    match: str,
) -> None:
    with pytest.raises(ValueError, match=match):
        Memory(layout=MemoryLayoutConfig(memories_dir=memories_dir), generate=None)


@pytest.mark.parametrize(
    ("sessions_dir", "match"),
    [
        ("/sessions", "sessions_dir must be relative"),
        ("../sessions", "sessions_dir must not escape root"),
        ("", "sessions_dir must be non-empty"),
        (".", "sessions_dir must be non-empty"),
    ],
)
def test_memory_capability_rejects_invalid_sessions_dir(
    sessions_dir: str,
    match: str,
) -> None:
    with pytest.raises(ValueError, match=match):
        Memory(layout=MemoryLayoutConfig(sessions_dir=sessions_dir), generate=None)


def test_memory_capability_requires_read_or_generate() -> None:
    with pytest.raises(ValueError, match="Memory requires at least one of `read` or `generate`"):
        Memory(read=None, generate=None)


@pytest.mark.asyncio
async def test_memory_capability_instructions_requires_bound_session() -> None:
    capability = Memory(generate=None)

    with pytest.raises(ValueError, match="Memory capability is not bound to a SandboxSession"):
        await capability.instructions(Manifest())


def test_memory_generate_config_rejects_non_positive_recent_rollout_limit() -> None:
    with pytest.raises(
        ValueError,
        match=("MemoryGenerateConfig.max_raw_memories_for_consolidation must be greater than 0"),
    ):
        MemoryGenerateConfig(max_raw_memories_for_consolidation=0)


def test_memory_layout_config_defaults_match_codex_names() -> None:
    config = MemoryLayoutConfig()

    assert config.memories_dir == "memories"
    assert config.sessions_dir == "sessions"


def test_memory_generate_config_accepts_renamed_limit_field() -> None:
    config = MemoryGenerateConfig(max_raw_memories_for_consolidation=123)

    assert config.max_raw_memories_for_consolidation == 123


def test_memory_generate_config_normalizes_dictionary_model_settings() -> None:
    config = MemoryGenerateConfig(
        phase_one_model_settings={
            "reasoning": {"effort": "low"},
            "retry": {"max_retries": 0},
        },
        phase_two_model_settings={"temperature": 0.0, "store": False},
    )

    assert isinstance(config.phase_one_model_settings, ModelSettings)
    assert config.phase_one_model_settings.reasoning is not None
    assert config.phase_one_model_settings.reasoning.effort == "low"
    assert config.phase_one_model_settings.retry is not None
    assert config.phase_one_model_settings.retry.max_retries == 0
    assert isinstance(config.phase_two_model_settings, ModelSettings)
    assert config.phase_two_model_settings.temperature == 0.0
    assert config.phase_two_model_settings.store is False


def test_memory_generate_config_subclass_uses_declared_model_settings_types() -> None:
    config = cast(Any, _DeclaredProviderMemoryGenerateConfig)(
        phase_one_model_settings={"provider_field": "phase-one"},
        phase_two_model_settings={"provider_field": "phase-two"},
    )

    assert isinstance(config.phase_one_model_settings, _DeclaredProviderModelSettings)
    assert config.phase_one_model_settings.provider_field == "phase-one"
    assert isinstance(config.phase_two_model_settings, _DeclaredProviderModelSettings)
    assert config.phase_two_model_settings.provider_field == "phase-two"


def test_memory_generate_config_model_settings_field_types_describe_normalized_values() -> None:
    type_hints = get_type_hints(MemoryGenerateConfig)

    assert type_hints["phase_one_model_settings"] == ModelSettings | None
    assert type_hints["phase_two_model_settings"] == ModelSettings | None


def test_memory_generate_config_preserves_typed_model_settings() -> None:
    phase_one_settings = ModelSettings(reasoning={"effort": "low"})
    phase_two_settings = ModelSettings(temperature=0.2)
    config = MemoryGenerateConfig(
        phase_one_model_settings=phase_one_settings,
        phase_two_model_settings=phase_two_settings,
    )

    assert config.phase_one_model_settings is phase_one_settings
    assert config.phase_two_model_settings is phase_two_settings


@pytest.mark.parametrize(
    "field_name",
    ["phase_one_model_settings", "phase_two_model_settings"],
)
def test_memory_generate_config_preserves_forward_compatible_reasoning_settings(
    field_name: str,
) -> None:
    settings: dict[str, Any] = {field_name: {"reasoning": {"future_reasoning_option": "enabled"}}}

    config = MemoryGenerateConfig(**settings)
    model_settings = getattr(config, field_name)

    assert model_settings is not None
    assert model_settings.reasoning is not None
    assert model_settings.reasoning.model_extra == {"future_reasoning_option": "enabled"}


@pytest.mark.parametrize(
    "field_name",
    ["phase_one_model_settings", "phase_two_model_settings"],
)
def test_memory_generate_config_rejects_invalid_model_settings(field_name: str) -> None:
    settings: dict[str, Any] = {field_name: "invalid"}
    with pytest.raises(
        TypeError,
        match=f"MemoryGenerateConfig.{field_name} must be a ModelSettings instance or a dict",
    ):
        MemoryGenerateConfig(**settings)


def test_memory_generate_config_preserves_disabled_model_settings() -> None:
    config = MemoryGenerateConfig(phase_one_model_settings=None, phase_two_model_settings=None)

    assert config.phase_one_model_settings is None
    assert config.phase_two_model_settings is None


def test_memory_generate_config_rejects_too_many_raw_memories() -> None:
    with pytest.raises(
        ValueError,
        match=(
            "MemoryGenerateConfig.max_raw_memories_for_consolidation "
            "must be less than or equal to 4096"
        ),
    ):
        MemoryGenerateConfig(max_raw_memories_for_consolidation=4097)


@pytest.mark.asyncio
async def test_memory_capability_injects_truncated_memory_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    capability = Memory(generate=None)

    try:
        async with session:
            monkeypatch.setattr(memory_module, "_MEMORY_SUMMARY_MAX_TOKENS", 8)
            await session.mkdir("memories", parents=True)
            await session.write(
                Path("memories/memory_summary.md"),
                io.BytesIO(b"abcdefghijklmnopqrstuvwxyz" * 2),
            )
            capability.bind(session)

            instructions = await capability.instructions(session.state.manifest)

            assert instructions is not None
            assert (
                "memories/memory_summary.md (already provided below; do NOT open again)"
                in instructions
            )
            assert "MEMORY_SUMMARY BEGINS" in instructions
            assert "tokens truncated" in instructions
    finally:
        await client.delete(session)


@pytest.mark.asyncio
async def test_memory_capability_live_update_instructions() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    capability = Memory(generate=None)

    try:
        async with session:
            await session.mkdir("memories", parents=True)
            await session.write(
                Path("memories/memory_summary.md"),
                io.BytesIO(b"summary entry"),
            )
            capability.bind(session)

            instructions = await capability.instructions(session.state.manifest)

            assert instructions is not None
            assert "Memory is writable." in instructions
            assert "memories/MEMORY.md" in instructions
            assert "same turn" in instructions
            assert "Never update memories." not in instructions
    finally:
        await client.delete(session)


@pytest.mark.asyncio
async def test_memory_capability_renders_session_owned_paths_as_absolute_with_run_cwd() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    capability = Memory(generate=None)

    try:
        async with session:
            await session.mkdir("memories", parents=True)
            await session.write(
                Path("memories/memory_summary.md"),
                io.BytesIO(b"summary entry"),
            )
            capability.bind(session)
            capability.bind_workspace_scope(SandboxWorkspaceScope.from_cwd("tasks/task-a"))

            instructions = await capability.instructions(session.state.manifest)

            assert instructions is not None
            workspace_root = session.state.manifest.root
            assert (
                f"{workspace_root}/memories/memory_summary.md "
                "(already provided below; do NOT open again)" in instructions
            )
            assert f"{workspace_root}/memories/MEMORY.md" in instructions
            assert "summary entry" in instructions
    finally:
        await client.delete(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("memories_dir", [r"team\memory", "team//memory"])
async def test_memory_capability_preserves_layout_spelling_without_run_cwd(
    memories_dir: str,
) -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    capability = Memory(
        layout=MemoryLayoutConfig(memories_dir=memories_dir),
        generate=None,
    )

    try:
        async with session:
            await session.mkdir(Path(memories_dir), parents=True)
            await session.write(
                Path(memories_dir) / "memory_summary.md",
                io.BytesIO(b"summary entry"),
            )
            capability.bind(session)

            instructions = await capability.instructions(session.state.manifest)

            assert instructions is not None
            assert f"{memories_dir}/memory_summary.md" in instructions
            assert f"{memories_dir}/MEMORY.md" in instructions
    finally:
        await client.delete(session)


@pytest.mark.asyncio
async def test_memory_capability_uses_typed_layout_path_with_run_cwd() -> None:
    memories_dir = r"team\memory"
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    capability = Memory(
        layout=MemoryLayoutConfig(memories_dir=memories_dir),
        generate=None,
    )

    try:
        async with session:
            memory_dir_path = Path(memories_dir)
            await session.mkdir(memory_dir_path, parents=True)
            await session.write(
                memory_dir_path / "memory_summary.md",
                io.BytesIO(b"summary entry"),
            )
            capability.bind(session)
            capability.bind_workspace_scope(SandboxWorkspaceScope.from_cwd("tasks/task-a"))

            instructions = await capability.instructions(session.state.manifest)

            assert instructions is not None
            workspace_root = session.state.manifest.root
            assert (
                f"{workspace_root}/{memory_dir_path.as_posix()}/memory_summary.md" in instructions
            )
            assert f"{workspace_root}/{memory_dir_path.as_posix()}/MEMORY.md" in instructions
    finally:
        await client.delete(session)


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("streamed", "disabled", "include_data", "env_default", "expected"),
    [
        (False, False, False, "true", ModelTracing.ENABLED_WITHOUT_DATA),
        (True, False, True, "false", ModelTracing.ENABLED_WITHOUT_DATA),
        (True, False, True, "true", ModelTracing.ENABLED),
        (True, True, True, "true", ModelTracing.DISABLED),
    ],
)
async def test_memory_tracing_respects_run_and_environment(
    monkeypatch: pytest.MonkeyPatch,
    streamed: bool,
    disabled: bool,
    include_data: bool,
    env_default: str,
    expected: ModelTracing,
) -> None:
    monkeypatch.setenv("OPENAI_AGENTS_TRACE_INCLUDE_SENSITIVE_DATA", env_default)
    phase_two = ScriptedModel([[get_final_output_message("consolidated")]])

    # Exercise the Responses adapter because ScriptedModel does not populate span payloads.
    async def respond(request: httpx2.Request) -> httpx2.Response:
        assert "synthetic-rollout" in request.content.decode()
        return httpx2.Response(200, json=get_response_obj([_phase_one_message()]).model_dump())

    async with AsyncOpenAI(
        api_key="test-key",
        base_url="https://provider.example/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        memory = Memory(
            read=None,
            generate=MemoryGenerateConfig(
                phase_one_model=OpenAIResponsesModel(model="fake", openai_client=client),
                phase_two_model=phase_two,
            ),
        )
        agent = SandboxAgent(
            name="worker",
            model=ScriptedModel([[get_final_output_message("synthetic-rollout")]]),
            capabilities=[memory],
        )
        config = RunConfig(
            sandbox=SandboxRunConfig(client=FilesystemTestSandboxClient()),
            tracing_disabled=disabled,
            trace_include_sensitive_data=include_data,
        )
        if streamed:
            result = Runner.run_streamed(agent, "hello", run_config=config)
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, "hello", run_config=config)

    assert [call.tracing for call in phase_two.calls] == [expected]
    if disabled:
        assert not fetch_traces()
        assert not fetch_ordered_spans()
        return
    (data,) = [s.span_data for s in fetch_ordered_spans() if s.span_data.type == "response"]
    if expected is ModelTracing.ENABLED:
        assert "synthetic-rollout" in str(data.input)
        assert data.response is not None
    else:
        assert data.input is None
        assert data.response is None


@pytest.mark.asyncio
@pytest.mark.parametrize("runs", [("failed", "regular"), ("regular", "streamed")])
async def test_memory_tracing_disabled_for_shared_flush(runs: tuple[str, str]) -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    phase_one = ScriptedModel([[_phase_one_message()], [_phase_one_message()]], emit_traces=True)
    phase_two = ScriptedModel([[get_final_output_message("consolidated")]], emit_traces=True)
    memory = _memory_config(phase_one_model=phase_one, phase_two_model=phase_two)
    closed = False
    try:
        for run in runs:
            config = _run_config_for_session(session)
            config.tracing_disabled = run != "regular"
            step = (
                ModelStep.raise_error(RuntimeError("synthetic failure"))
                if run == "failed"
                else ModelStep(output=[get_final_output_message("done")])
            )
            agent = SandboxAgent(name="worker", model=ScriptedModel([step]), capabilities=[memory])
            if run == "failed":
                with pytest.raises(RuntimeError, match="synthetic failure"):
                    await Runner.run(agent, "failed run", run_config=config)
            elif run == "streamed":
                result = Runner.run_streamed(agent, "streamed", run_config=config)
                async for _ in result.stream_events():
                    pass
            else:
                await Runner.run(agent, "regular", run_config=config)

        assert not phase_one.calls
        prior_traces = fetch_traces()
        with trace("close") as caller, custom_span("parent") as parent:
            await session.aclose()
            closed = True
            assert get_current_trace() is caller
            assert get_current_span() is parent
        assert fetch_traces() == [*prior_traces, caller]
        names = [
            getattr(span.span_data, "name", None)
            for span in fetch_ordered_spans()
            if span.trace_id == caller.trace_id
        ]
        assert names == ["parent", "sandbox.stop", "sandbox.shutdown"]
        assert [call.tracing for call in phase_one.calls] == [ModelTracing.DISABLED] * 2
        assert [call.tracing for call in phase_two.calls] == [ModelTracing.DISABLED]
    finally:
        await _cleanup_session(client, session, close=not closed)


@pytest.mark.asyncio
async def test_memory_tracing_survives_pre_stop_checkpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_AGENTS_TRACE_INCLUDE_SENSITIVE_DATA", "true")
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    phase_one = ScriptedModel([[_phase_one_message()], [_phase_one_message()]])
    phase_two = ScriptedModel(
        [[get_final_output_message("saved")], [get_final_output_message("done")]]
    )
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel([[get_final_output_message("one")], [get_final_output_message("two")]]),
        capabilities=[_memory_config(phase_one_model=phase_one, phase_two_model=phase_two)],
    )
    config = _run_config_for_session(session)
    config.group_id = "chat"
    config.trace_include_sensitive_data = False
    try:
        await Runner.run(agent, "before-checkpoint", run_config=config)
        await session.run_pre_stop_hooks()
        await session.stop()
        assert len(phase_two.calls) == 1
        config.trace_include_sensitive_data = True
        await Runner.run(agent, "after-checkpoint", run_config=config)
    finally:
        await _cleanup_session(client, session)

    prompt = _extract_user_text_from_model_input(phase_one.calls[1].input)
    assert "before-checkpoint" in prompt and "after-checkpoint" in prompt
    for model in (phase_one, phase_two):
        assert [call.tracing for call in model.calls] == [ModelTracing.ENABLED_WITHOUT_DATA] * 2


@pytest.mark.asyncio
async def test_sandbox_memory_writes_rollouts_and_memory_files() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    phase_one_model = ScriptedModel(steps=[[_phase_one_message()]])
    phase_two_model = ScriptedModel(
        steps=[
            [
                _patch_update_call("memory-md", "memories/MEMORY.md", "memory entry"),
                _patch_update_call("memory-summary", "memories/memory_summary.md", "summary entry"),
            ]
        ]
    )
    phase_two_model.enqueue([get_final_output_message("consolidated")])
    memory = _memory_config(
        extra_prompt="Track durable user preferences.",
        phase_one_model=phase_one_model,
        phase_two_model=phase_two_model,
    )
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel(steps=[[get_final_output_message("done")]]),
        instructions="Worker.",
        capabilities=[memory],
    )

    closed = False
    try:
        result = await Runner.run(
            agent,
            "hello",
            run_config=_run_config_for_session(session),
        )

        root = Path(session.state.manifest.root)
        rollouts = sorted((root / "sessions").glob("*.jsonl"))

        assert result.final_output == "done"
        assert len(rollouts) == 1
        assert not phase_one_model.calls

        await session.aclose()
        closed = True

        raw_memories = sorted((root / "memories" / "raw_memories").glob("*.md"))
        rollout_summaries = sorted((root / "memories" / "rollout_summaries").glob("*.md"))

        assert len(raw_memories) == 1
        assert len(rollout_summaries) == 1
        assert (root / "memories" / "MEMORY.md").read_text() == "memory entry\n"
        assert (root / "memories" / "memory_summary.md").read_text() == "summary entry\n"
        assert "rollout_id: " in (root / "memories" / "raw_memories.md").read_text()
        assert "updated_at: " in (root / "memories" / "raw_memories.md").read_text()
        assert "rollout_path: sessions/" in (root / "memories" / "raw_memories.md").read_text()
        assert (
            "rollout_summary_file: rollout_summaries/"
            in (root / "memories" / "raw_memories.md").read_text()
        )
        assert "terminal_state: completed" in (root / "memories" / "raw_memories.md").read_text()
        assert "session_id: " in rollout_summaries[0].read_text()
        assert "updated_at: " in rollout_summaries[0].read_text()
        assert "rollout_path: sessions/" in rollout_summaries[0].read_text()
        assert "terminal_state: completed" in rollout_summaries[0].read_text()
        assert '"terminal_state":"completed"' in _extract_user_text(phase_one_model)
        assert bool(phase_one_model.calls)
        system_instructions = phase_one_model.calls[0].system_instructions
        assert system_instructions is not None
        assert "DEVELOPER-SPECIFIC EXTRA GUIDANCE" in system_instructions
        assert "Track durable user preferences." in system_instructions
        assert bool(phase_two_model.calls)
        assert "DEVELOPER-SPECIFIC EXTRA GUIDANCE" in _extract_user_text(phase_two_model)
        assert "Track durable user preferences." in _extract_user_text(phase_two_model)
    finally:
        await _cleanup_session(client, session, close=not closed)


@pytest.mark.asyncio
async def test_sandbox_memory_uses_custom_layout() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    phase_two_model = ScriptedModel(
        steps=[
            [
                _patch_update_call("memory-md", "agent_memory/MEMORY.md", "memory entry"),
                _patch_update_call(
                    "memory-summary", "agent_memory/memory_summary.md", "summary entry"
                ),
            ]
        ]
    )
    phase_two_model.enqueue([get_final_output_message("consolidated")])
    memory = Memory(
        layout=MemoryLayoutConfig(memories_dir="agent_memory", sessions_dir="agent_sessions"),
        read=None,
        generate=MemoryGenerateConfig(
            phase_one_model=ScriptedModel(steps=[[_phase_one_message()]]),
            phase_two_model=phase_two_model,
        ),
    )
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel(steps=[[get_final_output_message("done")]]),
        instructions="Worker.",
        capabilities=[memory],
    )

    closed = False
    try:
        await Runner.run(
            agent,
            "hello",
            run_config=_run_config_for_session(session),
        )

        root = Path(session.state.manifest.root)
        assert len(list((root / "agent_sessions").glob("*.jsonl"))) == 1

        await session.aclose()
        closed = True

        assert (root / "agent_memory" / "MEMORY.md").read_text() == "memory entry\n"
        assert (root / "agent_memory" / "memory_summary.md").read_text() == "summary entry\n"
    finally:
        await _cleanup_session(client, session, close=not closed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hypothesis", ["Contact healthcare teams.", "  ", None], ids=["saved", "blank", "missing"]
)
async def test_multi_agent_memory_example(
    monkeypatch: pytest.MonkeyPatch, hypothesis: str | None
) -> None:
    # The memory manager needs persistent files across runs and extraction during session close.
    client = _DeleteTrackingFilesystemTestSandboxClient()
    monkeypatch.setattr(memory_example, "UnixLocalSandboxClient", lambda: client)
    model = ScriptedModel(steps=[[get_final_output_message("Focus on healthcare.")]])
    if hypothesis is not None:
        model.enqueue(
            [
                ResponseCustomToolCall(
                    type="custom_tool_call",
                    name="apply_patch",
                    call_id="hypothesis",
                    input=json.dumps(
                        {
                            "type": "create_file",
                            "path": "gtm_hypothesis.md",
                            "diff": f"+{hypothesis}\n",
                        }
                    ),
                )
            ]
        )
    model.enqueue([get_final_output_message("Saved the hypothesis.")])
    model.enqueue([get_final_output_message("Fixed the invoice.")])
    monkeypatch.setattr(memory_example, "RunConfig", partial(RunConfig, model=model))
    extraction = ScriptedModel(
        steps=[[_phase_one_message(slug="", summary="", raw_memory="")] for _ in range(2)]
    )
    generate = MemoryGenerateConfig(phase_one_model=extraction, phase_two_model=ScriptedModel())
    monkeypatch.setattr(memory_example, "Memory", partial(Memory, generate=generate))

    if hypothesis and hypothesis.strip():
        await memory_example.main(model="offline")
    else:
        error = WorkspaceReadNotFoundError if hypothesis is None else RuntimeError
        with pytest.raises(error, match="gtm_hypothesis"):
            await memory_example.main(model="offline")

    assert len(extraction.calls) == 2
    assert len(client.deleted_roots) == 1
    assert not client.deleted_roots[0].exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["empty", "malformed", "missing-turn", "duplicate", "mixed", "extra", "missing-engineering"],
)
async def test_multi_agent_memory_example_rejects_bad_transcripts(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    def segment(prompt: str, session_id: str = memory_example.GTM_SESSION_ID) -> bytes:
        return (
            json.dumps({"rollout_id": session_id, "input": [{"role": "user", "content": prompt}]})
            + "\n"
        ).encode()

    first = segment(memory_example.GTM_TURN_1)
    second = segment(memory_example.GTM_TURN_2)
    transcripts = {
        "empty": b"",
        "malformed": first + b"invalid\n",
        "missing-turn": first,
        "duplicate": first + first,
        "mixed": first + segment(memory_example.GTM_TURN_2, memory_example.ENGINEERING_SESSION_ID),
        "extra": first + second + segment(memory_example.ENGINEERING_TURN),
        "missing-engineering": first + second,
    }
    missing = WorkspaceReadNotFoundError(
        path=Path("sessions/engineering/eng-invoice-test-fix.jsonl")
    )
    sandbox = scripted_sandbox_session(
        [
            {"method": "read", "result": io.BytesIO(b"Outreach plan")},
            {"method": "read", "result": io.BytesIO(transcripts[case])},
            {"method": "read", "error": missing},
        ]
    )
    client = AsyncMock()
    client.create.return_value = sandbox
    monkeypatch.setattr(memory_example, "UnixLocalSandboxClient", lambda: client)
    monkeypatch.setattr(memory_example, "Runner", AsyncMock())

    if case == "missing-engineering":
        with pytest.raises(WorkspaceReadNotFoundError, match="sessions/engineering"):
            await memory_example.main(model="offline")
    else:
        with pytest.raises(RuntimeError, match="sessions/gtm"):
            await memory_example.main(model="offline")
    assert not await sandbox.running()
    client.delete.assert_awaited_once_with(sandbox)


@pytest.mark.asyncio
async def test_sandbox_memory_supports_multiple_generating_layouts_in_one_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_AGENTS_TRACE_INCLUDE_SENSITIVE_DATA", "true")
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    phase_two_model_a = ScriptedModel(
        steps=[
            [
                _patch_update_call("a-memory", "agent_a_memory/MEMORY.md", "agent a entry"),
                _patch_update_call(
                    "a-summary",
                    "agent_a_memory/memory_summary.md",
                    "agent a summary",
                ),
            ]
        ]
    )
    phase_two_model_a.enqueue([get_final_output_message("agent a consolidated")])
    phase_two_model_b = ScriptedModel(
        steps=[
            [
                _patch_update_call("b-memory", "agent_b_memory/MEMORY.md", "agent b entry"),
                _patch_update_call(
                    "b-summary",
                    "agent_b_memory/memory_summary.md",
                    "agent b summary",
                ),
            ]
        ]
    )
    phase_two_model_b.enqueue([get_final_output_message("agent b consolidated")])
    memory_a = _memory_config(
        layout=MemoryLayoutConfig(memories_dir="agent_a_memory", sessions_dir="agent_a_sessions"),
        phase_one_model=ScriptedModel(steps=[[_phase_one_message(raw_memory="agent a raw\n")]]),
        phase_two_model=phase_two_model_a,
    )
    memory_b = _memory_config(
        layout=MemoryLayoutConfig(memories_dir="agent_b_memory", sessions_dir="agent_b_sessions"),
        phase_one_model=ScriptedModel(steps=[[_phase_one_message(raw_memory="agent b raw\n")]]),
        phase_two_model=phase_two_model_b,
    )
    agent_a = SandboxAgent(
        name="agent-a",
        model=ScriptedModel(steps=[[get_final_output_message("a done")]]),
        instructions="Agent A.",
        capabilities=[memory_a],
    )
    agent_b = SandboxAgent(
        name="agent-b",
        model=ScriptedModel(steps=[[get_final_output_message("b done")]]),
        instructions="Agent B.",
        capabilities=[memory_b],
    )

    closed = False
    try:
        config_a = _run_config_for_session(session)
        config_a.tracing_disabled = True
        await Runner.run(agent_a, "first", run_config=config_a)
        await Runner.run(agent_b, "second", run_config=_run_config_for_session(session))

        root = Path(session.state.manifest.root)
        assert len(list((root / "agent_a_sessions").glob("*.jsonl"))) == 1
        assert len(list((root / "agent_b_sessions").glob("*.jsonl"))) == 1

        await session.aclose()
        closed = True

        assert phase_two_model_a.calls[0].tracing is ModelTracing.DISABLED
        assert phase_two_model_b.calls[0].tracing is ModelTracing.ENABLED
        assert (root / "agent_a_memory" / "MEMORY.md").read_text() == "agent a entry\n"
        assert (root / "agent_b_memory" / "MEMORY.md").read_text() == "agent b entry\n"
    finally:
        await _cleanup_session(client, session, close=not closed)


@pytest.mark.asyncio
async def test_sandbox_memory_rejects_different_generate_configs_for_same_layout() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    memory = _memory_config()
    different_memory = _memory_config(
        phase_one_model=ScriptedModel(steps=[[_phase_one_message(raw_memory="different\n")]])
    )

    try:
        get_or_create_memory_generation_manager(session=session, memory=memory)

        with pytest.raises(UserError, match="different Memory generation config"):
            get_or_create_memory_generation_manager(session=session, memory=different_memory)
    finally:
        await _cleanup_session(client, session)


@pytest.mark.asyncio
async def test_sandbox_memory_rollout_payload_uses_validated_rollout_id() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    memory = _memory_config()

    try:
        manager = get_or_create_memory_generation_manager(session=session, memory=memory)
        await manager.enqueue_rollout_payload(
            {
                "updated_at": "2026-04-15T00:00:00+00:00",
                "rollout_id": "payload-id",
                "input": [],
                "generated_items": [],
                "terminal_metadata": {"terminal_state": "completed", "has_final_output": False},
            },
            rollout_id="canonical-id",
        )

        root = Path(session.state.manifest.root)
        rollout_path = root / "sessions" / "canonical-id.jsonl"
        payload = json.loads(rollout_path.read_text())
        assert payload["rollout_id"] == "canonical-id"
    finally:
        await client.delete(session)


@pytest.mark.asyncio
async def test_sandbox_memory_rejects_different_sessions_dirs_for_same_memories_dir() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    first_memory = _memory_config(
        layout=MemoryLayoutConfig(memories_dir="shared_memory", sessions_dir="sessions_a")
    )
    second_memory = _memory_config(
        layout=MemoryLayoutConfig(memories_dir="shared_memory", sessions_dir="sessions_b")
    )

    try:
        get_or_create_memory_generation_manager(session=session, memory=first_memory)

        with pytest.raises(UserError, match="already has a Memory generation capability"):
            get_or_create_memory_generation_manager(session=session, memory=second_memory)
    finally:
        await _cleanup_session(client, session)


@pytest.mark.asyncio
async def test_sandbox_memory_rejects_shared_sessions_dir_for_different_memories_dirs() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    first_memory = _memory_config(
        layout=MemoryLayoutConfig(memories_dir="memory_a", sessions_dir="shared_sessions")
    )
    second_memory = _memory_config(
        layout=MemoryLayoutConfig(memories_dir="memory_b", sessions_dir="shared_sessions")
    )

    try:
        get_or_create_memory_generation_manager(session=session, memory=first_memory)

        with pytest.raises(UserError, match="sessions_dir='shared_sessions'"):
            get_or_create_memory_generation_manager(session=session, memory=second_memory)
    finally:
        await _cleanup_session(client, session)


@pytest.mark.asyncio
async def test_sandbox_memory_groups_segments_by_sdk_session_until_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_AGENTS_TRACE_INCLUDE_SENSITIVE_DATA", "true")
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    phase_one_model = ScriptedModel(steps=[[_phase_one_message(raw_memory="joined raw\n")]])
    phase_two_model = ScriptedModel(
        steps=[
            [
                _patch_update_call("memory-md", "memories/MEMORY.md", "joined entry"),
                _patch_update_call(
                    "memory-summary", "memories/memory_summary.md", "joined summary"
                ),
            ]
        ]
    )
    phase_two_model.enqueue([get_final_output_message("joined")])
    memory = _memory_config(
        phase_one_model=phase_one_model,
        phase_two_model=phase_two_model,
    )
    first_agent = SandboxAgent(
        name="first-worker",
        model=ScriptedModel(steps=[[get_final_output_message("first done")]]),
        instructions="Worker.",
        capabilities=[memory],
    )
    second_agent = SandboxAgent(
        name="second-worker",
        model=ScriptedModel(steps=[[get_final_output_message("second done")]]),
        instructions="Worker.",
        capabilities=[memory],
    )

    closed = False
    try:
        chat_session = SQLiteSession("chat-session")
        run_config = _run_config_for_session(session)
        run_config.trace_include_sensitive_data = False
        first = await Runner.run(
            first_agent,
            "first",
            session=chat_session,
            run_config=run_config,
        )
        run_config.trace_include_sensitive_data = True
        second = await Runner.run(
            second_agent,
            "second",
            session=chat_session,
            run_config=run_config,
        )

        root = Path(session.state.manifest.root)
        rollouts = sorted((root / "sessions").glob("*.jsonl"))
        assert first.final_output == "first done"
        assert second.final_output == "second done"
        assert len(rollouts) == 1
        assert rollouts[0].name == "chat-session.jsonl"
        assert len(rollouts[0].read_text().splitlines()) == 2
        segments = [json.loads(line) for line in rollouts[0].read_text().splitlines()]
        assert list(segments[0])[:4] == [
            "updated_at",
            "rollout_id",
            "input",
            "generated_items",
        ]
        assert segments[0]["input"] == [{"content": "first", "role": "user"}]
        assert segments[1]["input"] == [{"content": "second", "role": "user"}]
        assert not phase_one_model.calls

        await session.aclose()
        closed = True

        prompt = _extract_user_text(phase_one_model)
        assert phase_one_model.calls[0].tracing is ModelTracing.ENABLED_WITHOUT_DATA
        assert phase_two_model.calls[0].tracing is ModelTracing.ENABLED_WITHOUT_DATA
        assert "first" in prompt
        assert "second" in prompt
        assert '"segment_count":2' in prompt
        raw_memory_files = list((root / "memories" / "raw_memories").glob("*.md"))
        assert len(raw_memory_files) == 1
        assert f"updated_at: {segments[-1]['updated_at']}\n" in raw_memory_files[0].read_text()
        assert (root / "memories" / "MEMORY.md").read_text() == "joined entry\n"
    finally:
        await _cleanup_session(client, session, close=not closed)


@pytest.mark.asyncio
async def test_sandbox_memory_fallback_does_not_mutate_run_config() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    agent_model = ScriptedModel()
    agent_model.extend(
        [
            [get_final_output_message("first done")],
            [get_final_output_message("second done")],
        ]
    )
    agent = SandboxAgent(
        name="worker",
        model=agent_model,
        instructions="Worker.",
        capabilities=[_memory_config()],
    )

    try:
        run_config = _run_config_for_session(session)
        await Runner.run(
            agent,
            "first",
            session=SQLiteSession("first-chat"),
            run_config=run_config,
        )
        await Runner.run(
            agent,
            "second",
            session=SQLiteSession("second-chat"),
            run_config=run_config,
        )

        root = Path(session.state.manifest.root)
        rollouts = sorted(path.name for path in (root / "sessions").glob("*.jsonl"))
        assert rollouts == ["first-chat.jsonl", "second-chat.jsonl"]
    finally:
        await _cleanup_session(client, session)


@pytest.mark.asyncio
async def test_sandbox_memory_uses_conversation_id_when_sdk_session_is_absent() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel(steps=[[get_final_output_message("done")]]),
        instructions="Worker.",
        capabilities=[_memory_config()],
    )

    try:
        result = await Runner.run(
            agent,
            "remember this conversation",
            conversation_id="conversation-123",
            run_config=_run_config_for_session(session),
        )

        root = Path(session.state.manifest.root)
        rollouts = sorted((root / "sessions").glob("*.jsonl"))
        assert result.final_output == "done"
        assert len(rollouts) == 1
        assert rollouts[0].name == "conversation-123.jsonl"
    finally:
        await _cleanup_session(client, session)


@pytest.mark.asyncio
async def test_sandbox_memory_uses_group_id_when_sdk_session_is_absent() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    agent_model = ScriptedModel()
    agent_model.extend(
        [
            [get_final_output_message("first done")],
            [get_final_output_message("second done")],
        ]
    )
    agent = SandboxAgent(
        name="worker",
        model=agent_model,
        instructions="Worker.",
        capabilities=[_memory_config()],
    )

    try:
        run_config = RunConfig(
            sandbox=SandboxRunConfig(session=session),
            group_id="trace-thread-123",
        )
        first = await Runner.run(agent, "first", run_config=run_config)
        second = await Runner.run(agent, "second", run_config=run_config)

        root = Path(session.state.manifest.root)
        rollouts = sorted((root / "sessions").glob("*.jsonl"))
        assert first.final_output == "first done"
        assert second.final_output == "second done"
        assert len(rollouts) == 1
        assert rollouts[0].name == "trace-thread-123.jsonl"
        assert len(rollouts[0].read_text().splitlines()) == 2
    finally:
        await _cleanup_session(client, session)


@pytest.mark.asyncio
async def test_sandbox_memory_uses_per_run_conversation_when_no_conversation_id() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    agent_model = ScriptedModel()
    agent_model.extend(
        [
            [get_final_output_message("first done")],
            [get_final_output_message("second done")],
        ]
    )
    agent = SandboxAgent(
        name="worker",
        model=agent_model,
        instructions="Worker.",
        capabilities=[_memory_config()],
    )

    try:
        run_config = _run_config_for_session(session)
        first = await Runner.run(agent, "first", run_config=run_config)
        second = await Runner.run(agent, "second", run_config=run_config)

        root = Path(session.state.manifest.root)
        rollouts = sorted(path.name for path in (root / "sessions").glob("*.jsonl"))
        assert first.final_output == "first done"
        assert second.final_output == "second done"
        assert len(rollouts) == 2
        assert all(name.startswith("run-") and name.endswith(".jsonl") for name in rollouts)
    finally:
        await _cleanup_session(client, session)


@pytest.mark.asyncio
async def test_sandbox_memory_caps_phase_two_selection_and_surfaces_removed_rollouts() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    phase_one_model = ScriptedModel()
    phase_one_model.extend(
        [
            [_phase_one_message(slug="first", raw_memory="first raw\n")],
            [_phase_one_message(slug="second", raw_memory="second raw\n")],
        ]
    )
    phase_two_model = ScriptedModel(
        steps=[
            [
                _patch_update_call("memory-md", "memories/MEMORY.md", "first entry"),
                _patch_update_call("memory-summary", "memories/memory_summary.md", "first summary"),
            ]
        ]
    )
    phase_two_model.enqueue([get_final_output_message("consolidated")])
    memory = _memory_config(
        max_raw_memories_for_consolidation=1,
        phase_one_model=phase_one_model,
        phase_two_model=phase_two_model,
    )
    agent_model = ScriptedModel()
    agent_model.extend(
        [
            [get_final_output_message("first done")],
            [get_final_output_message("second done")],
        ]
    )
    agent = SandboxAgent(
        name="worker",
        model=agent_model,
        instructions="Worker.",
        capabilities=[memory],
    )

    closed = False
    try:
        root = Path(session.state.manifest.root)
        await Runner.run(
            agent,
            "first",
            run_config=RunConfig(
                sandbox=SandboxRunConfig(session=session),
                group_id="first-chat",
            ),
        )
        await Runner.run(
            agent,
            "second",
            run_config=RunConfig(
                sandbox=SandboxRunConfig(session=session),
                group_id="second-chat",
            ),
        )

        assert len(list((root / "sessions").glob("*.jsonl"))) == 2

        await session.aclose()
        closed = True

        selection_payload = json.loads((root / "memories" / "phase_two_selection.json").read_text())
        selected_rollout_ids = [
            cast(str, item["rollout_id"]) for item in selection_payload["selected"]
        ]
        assert len(selected_rollout_ids) == 1

        merged_raw_memories = (root / "memories" / "raw_memories.md").read_text()
        assert "second raw" in merged_raw_memories
        assert "first raw" not in merged_raw_memories

        assert bool(phase_two_model.calls)
        prompt = _extract_user_text_from_model_input(phase_two_model.calls[0].input)
        assert "newly added since the last successful Phase 2 run: 1" in prompt
        assert f"rollout_id={selected_rollout_ids[0]}" in prompt
    finally:
        await _cleanup_session(client, session, close=not closed)


@pytest.mark.asyncio
async def test_phase_two_enforces_configured_turn_limit() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    model = ScriptedModel(
        steps=[
            [_patch_update_call("first-turn", "memories/MEMORY.md", "entry")],
            [get_final_output_message("done")],
        ]
    )
    try:
        memory_file = Path(session.state.manifest.root) / "memories" / "MEMORY.md"
        memory_file.parent.mkdir(parents=True)
        memory_file.write_text("")
        with pytest.raises(MaxTurnsExceeded):
            await run_phase_two(
                config=MemoryGenerateConfig(phase_two_model=model, phase_two_max_turns=1),
                memory_root="memories",
                selection=_empty_phase_two_selection(),
                run_config=_run_config_for_session(session),
            )
        assert len(model.calls) == 1
    finally:
        await _cleanup_session(client, session)


def test_memory_generate_config_preserves_positional_arguments_and_default_turn_limit() -> None:
    phase_one_settings = ModelSettings(temperature=0.1)
    phase_two_settings = ModelSettings(temperature=0.2)
    config = MemoryGenerateConfig(
        123, "phase-one", phase_one_settings, "phase-two", phase_two_settings, "guidance"
    )
    assert config.max_raw_memories_for_consolidation == 123
    assert config.phase_one_model == "phase-one"
    assert config.phase_one_model_settings is phase_one_settings
    assert config.phase_two_model == "phase-two"
    assert config.phase_two_model_settings is phase_two_settings
    assert config.extra_prompt == "guidance"
    assert config.phase_two_max_turns == 500


@pytest.mark.parametrize(
    ("turn_limit", "checkpoint"),
    [(1, False), (2, False), (None, False), (2, True)],
    ids=["exhausted", "completed", "default", "checkpoint"],
)
@pytest.mark.asyncio
async def test_sandbox_memory_consolidation_turn_budget_on_session_close(
    turn_limit: int | None,
    checkpoint: bool,
) -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    phase_two_model = ScriptedModel(
        steps=[
            [_patch_update_call("memory-md", "memories/MEMORY.md", "consolidated entry")],
            ModelStep(checkpoint_reason="reasoning_deadline_exceeded")
            if checkpoint
            else [get_final_output_message("done")],
        ]
    )
    memory = _memory_config(phase_two_model=phase_two_model)
    assert memory.generate is not None
    if turn_limit is not None:
        memory.generate.phase_two_max_turns = turn_limit
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel(steps=[[get_final_output_message("done")]]),
        capabilities=[memory],
    )
    root = Path(session.state.manifest.root)
    try:
        result = await Runner.run(
            agent, "hello", max_turns=1, run_config=_run_config_for_session(session)
        )
        assert result.final_output == "done"
        manager = get_or_create_memory_generation_manager(session=session, memory=memory)
        selection_path = root / "memories" / "phase_two_selection.json"
        previous_selection = '{"selected": []}\n'
        selection_path.write_text(previous_selection)

        await session.aclose()

        assert len(phase_two_model.calls) == (1 if turn_limit == 1 else 2)
        assert (root / "memories" / "MEMORY.md").read_text() == "consolidated entry\n"
        if turn_limit == 1 or checkpoint:
            assert selection_path.read_text() == previous_selection
            assert len(manager._pending_phase_two_rollout_ids) == 1
        else:
            assert len(json.loads(selection_path.read_text())["selected"]) == 1
            assert manager._pending_phase_two_rollout_ids == []
        assert manager._worker_task is None
        assert manager._queue.empty()
        assert memory_manager_module._MEMORY_GENERATION_MANAGERS.get(session) is None
    finally:
        await client.delete(session)


@pytest.mark.asyncio
async def test_sandbox_memory_turn_exhaustion_releases_runner_owned_session() -> None:
    client = _DeleteTrackingFilesystemTestSandboxClient()
    phase_two_model = ScriptedModel(
        steps=[
            [_patch_update_call("first-turn", "memories/MEMORY.md", "entry")],
            [get_final_output_message("done")],
        ]
    )
    memory = _memory_config(phase_two_model=phase_two_model)
    assert memory.generate is not None
    memory.generate.phase_two_max_turns = 1
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel(steps=[[get_final_output_message("done")]]),
        capabilities=[memory],
    )
    result = await Runner.run(
        agent, "hello", max_turns=1, run_config=RunConfig(sandbox=SandboxRunConfig(client=client))
    )
    assert result.final_output == "done"
    assert len(phase_two_model.calls) == 1
    assert len(client.deleted_roots) == 1
    assert not client.deleted_roots[0].exists()


@pytest.mark.asyncio
async def test_sandbox_memory_runs_phase_one_and_phase_two_on_session_close() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    phase_one_model = ScriptedModel(steps=[[_phase_one_message()]])
    phase_two_model = ScriptedModel(
        steps=[
            [
                _patch_update_call("memory-md", "memories/MEMORY.md", "shutdown entry"),
                _patch_update_call(
                    "memory-summary", "memories/memory_summary.md", "shutdown summary"
                ),
            ]
        ]
    )
    phase_two_model.enqueue([get_final_output_message("shutdown")])
    memory = _memory_config(
        phase_one_model=phase_one_model,
        phase_two_model=phase_two_model,
    )
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel(steps=[[get_final_output_message("done")]]),
        instructions="Worker.",
        capabilities=[memory],
    )

    root = Path(session.state.manifest.root)
    try:
        await Runner.run(agent, "hello", run_config=_run_config_for_session(session))
        manager = get_or_create_memory_generation_manager(session=session, memory=memory)
        await manager._queue.join()
        assert (root / "memories" / "MEMORY.md").read_text() == ""

        await session.aclose()

        assert (root / "memories" / "MEMORY.md").read_text() == "shutdown entry\n"
        assert (root / "memories" / "memory_summary.md").read_text() == "shutdown summary\n"
    finally:
        await client.delete(session)


@pytest.mark.asyncio
async def test_sandbox_memory_unregisters_manager_on_session_close() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    memory = _memory_config()

    try:
        manager = get_or_create_memory_generation_manager(session=session, memory=memory)

        managers_by_layout = memory_manager_module._MEMORY_GENERATION_MANAGERS.get(session)
        assert managers_by_layout is not None
        assert manager in managers_by_layout.values()

        await session.aclose()

        assert memory_manager_module._MEMORY_GENERATION_MANAGERS.get(session) is None
    finally:
        await client.delete(session)


class _FatalMemoryWorkerError(BaseException):
    pass


@pytest.mark.parametrize(
    "worker_error",
    [_FatalMemoryWorkerError("fatal"), asyncio.CancelledError()],
    ids=["base_exception", "cancelled_error"],
)
@pytest.mark.asyncio
async def test_sandbox_memory_flush_propagates_worker_base_exception_without_hanging(
    monkeypatch: pytest.MonkeyPatch,
    worker_error: BaseException,
) -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    memory = _memory_config()
    manager = get_or_create_memory_generation_manager(session=session, memory=memory)

    async def fail_processing(_rollout_file_name: str) -> None:
        raise worker_error

    monkeypatch.setattr(manager, "_process_rollout_file", fail_processing)

    try:
        await manager.enqueue_rollout_payload(
            {
                "updated_at": "2026-08-05T00:00:00+00:00",
                "input": [],
                "generated_items": [],
                "terminal_metadata": {
                    "terminal_state": "completed",
                    "has_final_output": False,
                },
            },
            rollout_id="fatal-worker",
        )

        with pytest.raises(type(worker_error)):
            await asyncio.wait_for(manager.flush(), timeout=1.0)

        assert manager._worker_task is None
        assert memory_manager_module._MEMORY_GENERATION_MANAGERS.get(session) is None
    finally:
        await client.delete(session)


@pytest.mark.asyncio
async def test_sandbox_memory_flush_parent_cancellation_stops_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    memory = _memory_config()
    manager = get_or_create_memory_generation_manager(session=session, memory=memory)
    worker_started = asyncio.Event()
    worker_cancelled = asyncio.Event()
    phase_two_called = False

    async def block_processing(_rollout_file_name: str) -> None:
        worker_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            worker_cancelled.set()

    async def record_phase_two() -> None:
        nonlocal phase_two_called
        phase_two_called = True

    monkeypatch.setattr(manager, "_process_rollout_file", block_processing)
    monkeypatch.setattr(manager, "_run_phase_two", record_phase_two)

    try:
        await manager.enqueue_rollout_payload(
            {
                "updated_at": "2026-08-05T00:00:00+00:00",
                "input": [],
                "generated_items": [],
                "terminal_metadata": {
                    "terminal_state": "completed",
                    "has_final_output": False,
                },
            },
            rollout_id="cancelled-flush",
        )
        flush_task = asyncio.create_task(manager.flush())
        await asyncio.wait_for(worker_started.wait(), timeout=1.0)
        flush_task.cancel()

        try:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(flush_task, timeout=1.0)
        finally:
            if not flush_task.done():
                flush_task.cancel()
            await asyncio.gather(flush_task, return_exceptions=True)

        assert worker_cancelled.is_set()
        assert manager._worker_task is None
        assert memory_manager_module._MEMORY_GENERATION_MANAGERS.get(session) is None
        assert not phase_two_called
    finally:
        await client.delete(session)


@pytest.mark.parametrize("streamed", [False, True], ids=["non_streamed", "streamed"])
@pytest.mark.parametrize(
    ("model_redacted", "tool_redacted"),
    [(True, False), (False, True), (False, False)],
    ids=["model_redacted", "tool_redacted", "diagnostic"],
)
@pytest.mark.asyncio
async def test_sandbox_memory_enqueue_failure_follows_both_data_policies(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    streamed: bool,
    model_redacted: bool,
    tool_redacted: bool,
) -> None:
    secret = "SECRET_SANDBOX_MEMORY_PAYLOAD"
    error = RuntimeError(secret)

    async def _raise_write_rollout(*args: Any, **kwargs: Any) -> Path:
        _ = args, kwargs
        raise error

    monkeypatch.setattr(memory_manager_module, "write_rollout", _raise_write_rollout)
    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", model_redacted)
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", tool_redacted)
    caplog.set_level(logging.WARNING)

    client = _DeleteTrackingFilesystemTestSandboxClient()
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel(steps=[[get_final_output_message("done")]]),
        instructions="Worker.",
        capabilities=[_memory_config()],
    )

    run_config = RunConfig(sandbox=SandboxRunConfig(client=client))
    result: RunResult | RunResultStreaming
    if streamed:
        result = Runner.run_streamed(agent, "hello", run_config=run_config)
        async for _ in result.stream_events():
            pass
        expected_message = "Failed to enqueue sandbox memory after streamed run"
    else:
        result = await Runner.run(agent, "hello", run_config=run_config)
        expected_message = "Failed to enqueue sandbox memory after run"

    assert result.final_output == "done"
    assert len(client.deleted_roots) == 1
    assert not client.deleted_roots[0].exists()

    record = next(
        record
        for record in caplog.records
        if expected_message in logging.Formatter().format(record)
    )
    redacted = model_redacted or tool_redacted
    if redacted:
        assert record.msg == "%s"
        assert record.args == (expected_message,)
        assert record.exc_info is None
        assert record.exc_text is None
        assert error not in record.__dict__.values()
        assert secret not in logging.Formatter().format(record)
    else:
        assert record.args == (expected_message, error)
        assert record.exc_info is not None
        assert record.exc_info[1] is error
        assert secret in logging.Formatter().format(record)


@pytest.mark.asyncio
async def test_sandbox_memory_marks_interrupted_runs_in_phase_one_prompt() -> None:
    client = FilesystemTestSandboxClient()
    session = await client.create(manifest=Manifest())
    phase_one_model = ScriptedModel(steps=[[_phase_one_message()]])
    phase_two_model = ScriptedModel(
        steps=[
            [
                _patch_update_call("memory-md", "memories/MEMORY.md", "interrupted entry"),
                _patch_update_call(
                    "memory-summary", "memories/memory_summary.md", "interrupted summary"
                ),
            ]
        ]
    )
    phase_two_model.enqueue([get_final_output_message("done")])
    memory = _memory_config(
        phase_one_model=phase_one_model,
        phase_two_model=phase_two_model,
    )
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel(steps=[[make_shell_call("approval-call")]]),
        instructions="Worker.",
        tools=[ShellTool(executor=lambda _request: "ok", needs_approval=True)],
        capabilities=[memory],
    )

    closed = False
    try:
        result = await Runner.run(
            agent,
            "interrupt me",
            run_config=_run_config_for_session(session),
        )

        assert result.interruptions
        await session.aclose()
        closed = True

        assert '"terminal_state":"interrupted"' in _extract_user_text(phase_one_model)
    finally:
        await _cleanup_session(client, session, close=not closed)
