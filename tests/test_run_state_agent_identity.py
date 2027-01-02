"""Agent graph identities and durable RunState ownership across save and restore."""

import copy
import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from openai.types.responses.response_output_item import McpListTools
from openai.types.shared.reasoning import Reasoning

from agents import (
    Agent,
    ApplyPatchTool,
    Handoff,
    HandoffInputData,
    ModelSettings,
    ProgrammaticToolCallingTool,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    RunResult,
    RunResultStreaming,
    RunState,
    UserError,
    handoff,
)
from agents._run_state_agent_identity import (
    _build_agent_identity_map,
    _build_agent_map,
    _capability_identity_signature,
)
from agents.decorators import tool
from agents.extensions.handoff_filters import remove_all_tools
from agents.guardrail import GuardrailFunctionOutput, OutputGuardrail, OutputGuardrailResult
from agents.items import HandoffCallItem, HandoffOutputItem, ModelResponse, ToolCallItem
from agents.models import get_default_model_settings
from agents.models.fake_id import FAKE_RESPONSES_ID
from agents.sandbox import Manifest, SandboxAgent
from agents.sandbox.capabilities.capability import Capability
from agents.testing import ModelStep, ScriptedModel, assistant_message, scripted_sandbox_session
from agents.tool import function_tool

from .model_test_helpers import get_exact_output_stream_step, get_response_obj
from .test_responses import get_function_tool_call, get_handoff_tool_call, get_text_message
from .utils.factories import make_run_state as make_state
from .utils.hitl import RecordingEditor


class _IdentityCapability(Capability):
    type: str = "identity"
    setting: str

    def __init__(self, *, setting: str) -> None:
        super().__init__(type="identity", **cast(Any, {"setting": setting}))


def _status_desk(calls: list[str], label: str, settings: ModelSettings) -> Agent[Any]:
    @tool(needs_approval=True)
    def check_status() -> str:
        calls.append(label)
        return label

    return Agent(name="desk", tools=[check_status], model_settings=settings.to_json_dict())


class TestRunState:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("explicit", "sticky"), [(True, True), (False, True), (False, False)])
    async def test_restore_after_return_from_same_name_agent(
        self, monkeypatch: pytest.MonkeyPatch, explicit: bool, sticky: bool
    ) -> None:
        calls: list[str] = []

        def graph() -> tuple[Agent[Any], Agent[Any], Agent[Any]]:
            @tool(needs_approval=True)
            def confirm() -> str:
                return "confirmed"

            root = Agent(name="root", tools=[confirm])

            def desk(label: str, settings: ModelSettings) -> Agent[Any]:
                @tool(needs_approval=True)
                def operate() -> str:
                    calls.append(label)
                    return label

                return Agent(
                    name="desk",
                    handoffs=[root],
                    tools=[operate],
                    model_settings=settings.to_json_dict(),
                )

            if explicit:
                a = desk("a", ModelSettings(temperature=0.1))
                b = desk("b", ModelSettings(temperature=0.2))
            else:
                a = desk("a", get_default_model_settings())
                b = desk("b", ModelSettings(reasoning=Reasoning(effort="low"), verbosity="low"))
            root.handoffs = [
                handoff(
                    a,
                    tool_name_override="select_a",
                    input_filter=remove_all_tools if sticky and not explicit else None,
                ),
                handoff(b, tool_name_override="select_b"),
            ]
            return root, a, b

        monkeypatch.setenv("OPENAI_DEFAULT_MODEL", "gpt-5.6-luna")
        root, _, _ = graph()
        steps = ["select_a", "transfer_to_root", "confirm", "select_b", "operate"]
        if sticky:
            steps.insert(1, "operate")
        model = ScriptedModel(
            [
                [get_function_tool_call(name, "{}", call_id=f"call-{i}")]
                for i, name in enumerate(steps)
            ]
        )
        config = RunConfig(model=model, tracing_disabled=True)
        paused = await Runner.run(root, "start", run_config=config)
        if sticky:
            state = paused.to_state()
            state.approve(state.get_interruptions()[0], always_approve=True)
            paused = await Runner.run(root, state, run_config=config)
        assert paused.last_agent is root
        saved = paused.to_state().to_string()

        monkeypatch.delenv("OPENAI_DEFAULT_MODEL")
        root, a, b = graph()
        restored = await RunState.from_string(root, saved)
        restored.approve(restored.get_interruptions()[0])
        result = await Runner.run(root, restored, run_config=config)
        assert result.last_agent is b
        assert result.interruptions[0].agent is b
        expected = ["a"] if sticky else []
        assert calls == expected
        state = result.to_state()
        if sticky:
            monkeypatch.setenv("OPENAI_DEFAULT_MODEL", "gpt-5.6-luna")
        else:
            # A only transferred control. Its earlier visit must survive B's approval and save.
            edges = [item for item in result.new_items if isinstance(item, HandoffOutputItem)]
            assert edges[0].target_agent is a and edges[1].source_agent is a
            state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        root, _, b = graph()
        restored = await RunState.from_string(root, saved)
        if sticky:
            (pending,) = restored.get_interruptions()
            assert pending.agent is b
            restored.approve(pending)
        result = await Runner.run(
            root,
            restored,
            run_config=RunConfig(
                model=ScriptedModel([[get_text_message("done")]]), tracing_disabled=True
            ),
        )
        assert result.last_agent is b
        assert calls == [*expected, "b"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("selected", "approve_first", "settings_case"),
        [
            ("a", False, "default"),
            ("a", True, "default"),
            ("b", False, "default"),
            ("b", True, "explicit"),
            ("a", True, "tie"),
        ],
    )
    async def test_restore_dictionary_settings_across_default_change(
        self,
        monkeypatch: pytest.MonkeyPatch,
        selected: str,
        approve_first: bool,
        settings_case: str,
    ) -> None:
        calls: list[str] = []

        def graph() -> tuple[Agent[Any], Agent[Any]]:
            settings = (
                ModelSettings(verbosity="low")
                if settings_case == "explicit"
                else get_default_model_settings()
            )
            a = _status_desk(calls, "a", settings)
            other = ModelSettings(verbosity="low")
            if settings_case != "tie":
                other.reasoning = Reasoning(effort="low")
            b = _status_desk(calls, "b", other)
            root = Agent(
                name="root",
                handoffs=[
                    handoff(
                        a,
                        tool_name_override="select_a",
                        input_filter=remove_all_tools if approve_first else None,
                        failure_error_function=lambda ctx, error: "Try again.",
                    ),
                    handoff(b, tool_name_override="select_b"),
                    # The desk name excludes this route even after filtering.
                    handoff(
                        Agent(name="other"),
                        tool_name_override=f"select_{selected}",
                        is_enabled=lambda ctx, agent: False,
                    ),
                ],
            )
            if settings_case == "explicit":
                # The same tool name has a different meaning on the next agent.
                a.handoffs = [handoff(b, tool_name_override=f"select_{selected}")]
                b.handoffs = [handoff(a, tool_name_override=f"select_{selected}")]
            return root, a if selected == "a" else b

        # Recreate the v0.30.0 settings and assert the key against its actual writer.
        monkeypatch.setenv("OPENAI_DEFAULT_MODEL", "gpt-5.6-luna")
        root, owner = graph()
        route = get_function_tool_call(f"select_{selected}", "{}", call_id="route")
        # The runner suppresses a completed duplicate even if the next desk offers that route.
        repeated = [copy.deepcopy(route)] if settings_case == "explicit" else []
        model = ScriptedModel(
            [
                [route],
                [*repeated, get_function_tool_call("check_status", "{}", call_id="status")],
                [get_text_message("done")],
            ]
        )
        config = RunConfig(model=model, tracing_disabled=True)
        paused = await Runner.run(root, "Check status", run_config=config)
        assert paused.interruptions[0].agent is owner
        state = paused.to_state()
        if approve_first:
            state.approve(state.get_interruptions()[0])
        saved = state.to_json()
        assert saved["$schemaVersion"] == "1.26"
        assert saved["current_agent"].get("identity", "desk") == (
            "desk#2" if selected == "a" or settings_case == "explicit" else "desk"
        )

        monkeypatch.delenv("OPENAI_DEFAULT_MODEL")
        root, owner = graph()
        root.handoffs.reverse()
        restored = await RunState.from_json(root, saved)
        assert restored.get_interruptions()[0].agent is owner
        if not approve_first:
            restored.approve(restored.get_interruptions()[0])
        assert not calls
        updated = restored.to_json()
        current = updated["current_agent"]
        saved_key = saved["current_agent"].get("identity", "desk")
        assert (
            updated["tool_use_tracker"][current.get("identity", "desk")]
            == saved["tool_use_tracker"][saved_key]
        )
        if settings_case == "tie":
            # Released readers require fresh consent for indistinguishable signatures.
            assert "function_tool_approvals" not in updated["context"]
            again = await Runner.run(root, restored, run_config=config)
            assert not calls and again.interruptions[0].agent is owner
            restored = again.to_state()
            restored.approve(restored.get_interruptions()[0])
        else:
            assert updated["context"]["function_tool_approvals"][0]["agent"] == current
        result = await Runner.run(root, restored, run_config=config)
        assert calls == [selected]
        assert result.last_agent is owner
        assert result.final_output == "done"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("case", ["direct", "return", "ambiguous"])
    async def test_resume_completed_fixed_handoff_across_default_change(
        self, monkeypatch: pytest.MonkeyPatch, case: str
    ) -> None:
        from .test_programmatic_tool_calling import _program, _program_output

        calls: list[str] = []
        editor = RecordingEditor()

        @tool(allowed_callers=["programmatic"])
        def lookup_inventory(sku: str) -> str:
            return "available"

        def copy_items(data: HandoffInputData) -> HandoffInputData:
            return data.clone(new_items=copy.deepcopy(data.new_items))

        def graph() -> tuple[Agent[Any], Agent[Any], Agent[Any]]:
            a = _status_desk(calls, "a", get_default_model_settings())
            b = _status_desk(
                calls, "b", ModelSettings(reasoning=Reasoning(effort="low"), verbosity="low")
            )
            root = Agent(
                name="root",
                handoffs=[
                    handoff(a, tool_name_override="pick_a"),
                    handoff(b, tool_name_override="pick_b"),
                ],
            )
            if case == "return":
                for desk in (a, b):
                    desk.tools.extend(
                        [
                            ProgrammaticToolCallingTool(),
                            lookup_inventory,
                            ApplyPatchTool(editor=editor),
                        ]
                    )
                    desk.handoffs = [
                        handoff(root, tool_name_override="back", input_filter=copy_items),
                        handoff(root, tool_name_override="other"),
                    ]
            if case == "ambiguous":
                # The checkpoint does not record which conditional route was enabled.
                root.handoffs.append(
                    handoff(b, tool_name_override="pick_a", is_enabled=lambda ctx, agent: False)
                )
            return root, a, b

        # Match the dictionary settings and saved ordinal from the v0.30.0 writer.
        monkeypatch.setenv("OPENAI_DEFAULT_MODEL", "gpt-5.6-luna")
        root, a, b = graph()
        selected = b if case == "return" else a
        first = [get_function_tool_call("pick_a", "{}", call_id="pick_a")]
        if case == "return":
            # Scripted messages reuse the same item ID across senders.
            first.insert(0, get_text_message("Forwarding"))
        steps = [get_exact_output_stream_step(first)]
        if case == "return":
            from openai.types.responses import (
                ResponseCompactionItem,
                ResponseCompletedEvent,
                ResponseConfigurationUpdateItem,
            )

            # The copied turn includes model output, a normalized local call and an ignored handoff.
            response = get_response_obj(
                [
                    get_text_message("Returning"),
                    get_function_tool_call(
                        "apply_patch",
                        json.dumps({"type": "create_file", "path": "test.txt", "diff": "+ok"}),
                        call_id="patch",
                    ),
                    _program(),
                    _program_output(),
                    McpListTools(id="list", type="mcp_list_tools", server_label="desk", tools=[]),
                    get_function_tool_call("back", "{}", call_id="back"),
                    get_function_tool_call("other", "{}", call_id="other"),
                ]
            )
            # The provider echoes the format outside the client's ordinary output union.
            summary = ResponseCompactionItem(
                type="compaction", id="cmp", encrypted_content="summary"
            )
            update = ResponseConfigurationUpdateItem.model_validate(
                {"type": "configuration_update", "id": "cu", "text": {"format": {"type": "text"}}}
            )
            response = response.model_copy(update={"output": [summary, update, *response.output]})
            steps.append(
                ModelStep.stream(
                    [
                        ResponseCompletedEvent(
                            type="response.completed", response=response, sequence_number=0
                        )
                    ]
                )
            )
            steps.append(
                get_exact_output_stream_step(
                    [get_function_tool_call("pick_b", "{}", call_id="pick_b")]
                )
            )
        model = ScriptedModel(steps)
        stream = Runner.run_streamed(
            root, "start", run_config=RunConfig(model=model, tracing_disabled=True)
        )
        async for event in stream.stream_events():
            if event.type == "agent_updated_stream_event" and event.new_agent is selected:
                stream.cancel(mode="after_turn")
        saved = stream.to_state().to_json()
        assert saved["current_step"] == {"type": "next_step_run_again"}
        assert saved["current_agent"] == (
            {"name": "desk"} if case == "return" else {"name": "desk", "identity": "desk#2"}
        )
        assert "function_tool_approvals" not in saved["context"]

        monkeypatch.delenv("OPENAI_DEFAULT_MODEL")
        root, a, b = graph()
        root.handoffs.reverse()
        if case == "ambiguous":
            with pytest.raises(UserError, match="ambiguous handoff destination"):
                await RunState.from_json(root, saved)
            return

        restored = await RunState.from_json(root, saved)
        updated = restored.to_json()
        selected, other = (b, a) if case == "return" else (a, b)
        assert updated["current_agent"] == (
            {"name": "desk", "identity": "desk#2"} if case == "return" else {"name": "desk"}
        )
        for history in ("generated_items", "session_items"):
            assert updated[history][-1]["target_agent"] == updated["current_agent"]
            if case == "return":
                # Only A ran between the first and last handoffs.
                turn = updated[history][3:-2]
                assert len(turn) == 12
                assert all(item["agent"] == {"name": "desk"} for item in turn)
        if case == "return":
            assert updated["tool_use_tracker"]["desk"] == saved["tool_use_tracker"]["desk#2"]
            assert "desk#2" not in updated["tool_use_tracker"]

        model = ScriptedModel([[get_text_message("done")]])
        config = RunConfig(model=model, tracing_disabled=True)
        result: RunResult | RunResultStreaming
        if case == "return":
            result = Runner.run_streamed(root, restored, run_config=config)
            async for _ in result.stream_events():
                pass
        else:
            result = await Runner.run(root, restored, run_config=config)
        assert result.last_agent is selected
        assert result.final_output == "done"
        assert len(model.calls) == 1
        assert model.calls[0].model_settings == selected.model_settings != other.model_settings
        assert not calls
        edges = [item for item in result.new_items if isinstance(item, HandoffOutputItem)]
        assert edges[-1].target_agent is selected
        if case == "return":
            assert len(editor.operations) == 1
            assert edges[0].target_agent is a and edges[1].source_agent is a
            assert all(item.agent is a for item in result.new_items[3:-3])

    @pytest.mark.asyncio
    async def test_filtered_message_keeps_owner_when_another_desk_uses_placeholder_id(self) -> None:
        from openai.types.responses import ResponseReasoningItem

        a = Agent(name="desk", model_settings=ModelSettings(temperature=0.1))
        b = Agent(name="desk", model_settings=ModelSettings(temperature=0.2))
        root = Agent(
            name="root",
            handoffs=[handoff(a, tool_name_override="swap", input_filter=remove_all_tools)],
        )
        a.handoffs = [handoff(b, tool_name_override="swap", input_filter=remove_all_tools)]
        b.handoffs = [handoff(a, tool_name_override="swap", input_filter=remove_all_tools)]
        model = ScriptedModel(
            [
                get_exact_output_stream_step(
                    [get_function_tool_call("swap", "{}", call_id="first")]
                ),
                get_exact_output_stream_step(
                    [
                        ResponseReasoningItem(type="reasoning", id="reason", summary=[]),
                        assistant_message("A", item_id="msg_a"),
                        get_function_tool_call("swap", "{}", call_id="next"),
                    ]
                ),
                get_exact_output_stream_step(
                    [
                        assistant_message("B", item_id=FAKE_RESPONSES_ID),
                        get_function_tool_call("swap", "{}", call_id="back"),
                    ]
                ),
            ]
        )
        stream = Runner.run_streamed(
            root, "start", run_config=RunConfig(model=model, tracing_disabled=True)
        )
        async for event in stream.stream_events():
            if (
                event.type == "agent_updated_stream_event"
                and event.new_agent is a
                and len(model.calls) == 3
            ):
                stream.cancel(mode="after_turn")

        saved = stream.to_state().to_json()
        # Removing the reasoning item also strips A's real message ID.
        assert [item["raw_item"]["id"] for item in saved["generated_items"]] == [
            FAKE_RESPONSES_ID
        ] * 2
        restored = await RunState.from_json(root, saved)
        updated = restored.to_json()
        for history in ("generated_items", "session_items"):
            assert [item["agent"] for item in updated[history]] == [
                item["agent"] for item in saved[history]
            ]
        result = await Runner.run(
            root,
            restored,
            run_config=RunConfig(
                model=ScriptedModel([[get_text_message("done")]]), tracing_disabled=True
            ),
        )
        first, second, final = result.new_items
        assert first.agent is a and second.agent is b and final.agent is a

    @pytest.mark.asyncio
    async def test_nested_approval_uses_restored_handoff_owner(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []
        child_config = RunConfig(
            model=ScriptedModel(
                [
                    [get_function_tool_call("select_a", "{}", call_id="select")],
                    [get_function_tool_call("check_status", "{}", call_id="status")],
                    [get_text_message("checked")],
                ]
            ),
            tracing_disabled=True,
        )

        def graph() -> tuple[Agent[Any], Agent[Any]]:
            a = _status_desk(calls, "a", get_default_model_settings())
            b = _status_desk(
                calls, "b", ModelSettings(reasoning=Reasoning(effort="low"), verbosity="low")
            )
            child = Agent(
                name="root",
                handoffs=[
                    handoff(a, tool_name_override="select_a"),
                    handoff(b, tool_name_override="select_b"),
                ],
            )
            ask = child.as_tool(
                tool_name="ask",
                tool_description="Ask the desk.",
                run_config=child_config,
                failure_error_function=None,
            )
            return Agent(name="manager", tools=[ask]), a

        monkeypatch.setenv("OPENAI_DEFAULT_MODEL", "gpt-5.6-luna")
        root, _ = graph()
        config = RunConfig(
            model=ScriptedModel(
                [
                    [get_function_tool_call("ask", '{"input":"status"}', call_id="ask")],
                    [get_text_message("done")],
                ]
            ),
            tracing_disabled=True,
        )
        saved = (await Runner.run(root, "start", run_config=config)).to_state().to_json()
        monkeypatch.delenv("OPENAI_DEFAULT_MODEL")
        root, a = graph()
        restored = await RunState.from_json(root, saved)
        (pending,) = restored.get_interruptions()
        assert pending.agent is a
        restored.approve(pending)
        restored = await RunState.from_string(root, restored.to_string())
        result = await Runner.run(root, restored, run_config=config)
        assert result.last_agent is root
        assert result.final_output == "done"
        assert calls == ["a"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("filter_last", [False, True])
    async def test_copied_handoff_keeps_original_destination_on_resave(
        self, monkeypatch: pytest.MonkeyPatch, filter_last: bool
    ) -> None:
        calls: list[str] = []

        def copy_items(data: HandoffInputData) -> HandoffInputData:
            return data.clone(new_items=copy.deepcopy(data.new_items))

        def graph() -> tuple[Agent[Any], Agent[Any], Agent[Any]]:
            a = _status_desk(calls, "a", get_default_model_settings())
            b = _status_desk(
                calls, "b", ModelSettings(reasoning=Reasoning(effort="low"), verbosity="low")
            )
            root = Agent(
                name="root",
                handoffs=[
                    handoff(a, tool_name_override="select_a", input_filter=copy_items),
                    handoff(
                        b,
                        tool_name_override="select_b",
                        input_filter=remove_all_tools if filter_last else None,
                    ),
                ],
            )
            a.handoffs = [handoff(root, input_filter=copy_items)]
            b.handoffs = [handoff(root, input_filter=copy_items)]
            return root, a, b

        monkeypatch.setenv("OPENAI_DEFAULT_MODEL", "gpt-5.6-luna")
        model = ScriptedModel(
            [
                [get_function_tool_call(name, "{}", call_id=name)]
                for name in ("select_a", "transfer_to_root", "select_b", "check_status")
            ]
        )
        paused = await Runner.run(
            graph()[0], "start", run_config=RunConfig(model=model, tracing_disabled=True)
        )
        state = paused.to_state()
        state.approve(state.get_interruptions()[0])
        saved = state.to_json()
        # The copied first transfer lost its suffix. Its bare target looks like B.
        assert saved["current_agent"] == {"name": "desk"}
        monkeypatch.delenv("OPENAI_DEFAULT_MODEL")
        root, a, b = graph()
        restored = await RunState.from_json(root, saved)
        assert restored.get_interruptions()[0].agent is b
        updated = restored.to_json()
        for key in ("generated_items", "session_items"):
            transfers = [item for item in updated[key] if item["type"] == "handoff_output_item"]
            if filter_last and key == "generated_items":
                assert not transfers
            else:
                assert transfers[0]["target_agent"] == {"name": "desk"}
        restored = await RunState.from_json(root, updated)
        assert not calls
        result = await Runner.run(
            root,
            restored,
            run_config=RunConfig(
                model=ScriptedModel([[get_text_message("done")]]), tracing_disabled=True
            ),
        )
        first_transfer = next(
            item for item in result.new_items if isinstance(item, HandoffOutputItem)
        )
        assert first_transfer.target_agent is a
        back = next(
            item
            for item in result.new_items
            if isinstance(item, HandoffCallItem) and item.raw_item.call_id == "transfer_to_root"
        )
        assert back.agent is a
        assert result.last_agent is b
        assert calls == ["b"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("first, last", [("a", "b"), ("b", "a")])
    async def test_same_name_sender_selects_its_own_fixed_handoff(
        self, first: str, last: str
    ) -> None:
        calls: list[str] = []

        async def unavailable(ctx: RunContextWrapper[Any]) -> None:
            calls.append("unavailable")
            raise ValueError("Retry with another desk.")

        def graph() -> tuple[Agent[Any], Agent[Any]]:
            a = _status_desk(calls, "a", ModelSettings(temperature=0.1))
            b = _status_desk(calls, "b", ModelSettings(temperature=0.2))
            a.model = b.model = "gpt-4.1"
            a.handoffs = [handoff(b, tool_name_override="switch_desk")]
            b.handoffs = [handoff(a, tool_name_override="switch_desk")]
            root = Agent(
                name="root",
                handoffs=[
                    handoff(
                        a,
                        tool_name_override="try_desk",
                        on_handoff=unavailable,
                        failure_error_function=lambda ctx, error: "Try again.",
                    ),
                    handoff(a, tool_name_override="select_a"),
                    handoff(b, tool_name_override="select_b"),
                ],
            )
            return root, b if last == "b" else a

        config = RunConfig(
            model=ScriptedModel(
                [
                    [get_function_tool_call("try_desk", "{}", call_id="failed")],
                    [get_function_tool_call(f"select_{first}", "{}", call_id="select")],
                    [get_function_tool_call("switch_desk", "{}", call_id="switch")],
                    [get_function_tool_call("check_status", "{}", call_id="check")],
                    [get_text_message("done")],
                ]
            ),
            tracing_disabled=True,
        )
        paused = await Runner.run(graph()[0], "start", run_config=config)
        saved = paused.to_state().to_string()
        root, owner = graph()
        restored = await RunState.from_string(root, saved)
        (pending,) = restored.get_interruptions()
        assert pending.agent is owner
        restored.approve(pending)
        result = await Runner.run(root, restored, run_config=config)
        assert result.last_agent is owner
        assert calls == ["unavailable", last]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("origin", ["ignored", "previous_run", "filtered"])
    async def test_repeated_handoff_id_requires_a_transfer_in_this_run(self, origin: str) -> None:
        calls: list[str] = []

        def graph() -> tuple[Agent[Any], Agent[Any], Agent[Any]]:
            a = _status_desk(calls, "a", ModelSettings(temperature=0.1))
            b = _status_desk(calls, "b", ModelSettings(temperature=0.2))
            a.handoffs = [handoff(b, tool_name_override="switch")]
            b.handoffs = [handoff(a, tool_name_override="switch")]
            root = Agent(
                name="root",
                handoffs=[
                    handoff(
                        a,
                        tool_name_override="pick",
                        input_filter=remove_all_tools if origin == "filtered" else None,
                    ),
                    handoff(b, tool_name_override="switch"),
                ],
            )
            return root, a, b

        root, a, b = graph()
        context: RunContextWrapper[dict[str, str]] = RunContextWrapper(context={})
        switch = get_function_tool_call("switch", "{}", call_id="switch")
        pick = get_function_tool_call("pick", "{}", call_id="pick")
        history: list[Any] = []
        if origin == "previous_run":
            previous = await Runner.run(
                root,
                "first",
                context=context,
                run_config=RunConfig(
                    model=ScriptedModel(
                        [
                            [get_function_tool_call("pick", "{}", call_id="first")],
                            [switch],
                            [get_text_message("done")],
                        ]
                    ),
                    tracing_disabled=True,
                ),
            )
            assert previous.last_agent is b
            history = previous.to_input_list()
            first_turn = [pick]
        else:
            first_turn = [pick, switch]

        # An ignored sibling can execute later only if its result was filtered out.
        config = RunConfig(
            model=ScriptedModel(
                [
                    first_turn,
                    [copy.deepcopy(switch)],
                    [get_function_tool_call("check_status", "{}", call_id="status")],
                    [get_text_message("done")],
                ]
            ),
            tracing_disabled=True,
        )
        paused = await Runner.run(
            root,
            [*history, {"role": "user", "content": "next"}],
            context=context,
            run_config=config,
        )
        assert paused.last_agent is (b if origin == "filtered" else a)
        state = paused.to_state()
        state.approve(state.get_interruptions()[0])
        root, a, b = graph()
        restored = await RunState.from_json(root, state.to_json())
        owner = b if origin == "filtered" else a
        assert restored.get_interruptions()[0].agent is owner
        result = await Runner.run(root, restored, run_config=config)
        assert calls == ["b" if origin == "filtered" else "a"]
        assert result.last_agent is owner

    @pytest.mark.asyncio
    async def test_sticky_approval_from_an_earlier_run_keeps_its_owner(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []

        def graph() -> tuple[Agent[Any], Agent[Any], Agent[Any]]:
            a = _status_desk(calls, "a", get_default_model_settings())
            b = _status_desk(
                calls, "b", ModelSettings(reasoning=Reasoning(effort="low"), verbosity="low")
            )
            root = Agent(
                name="root",
                handoffs=[
                    handoff(a, tool_name_override="select_a"),
                    handoff(b, tool_name_override="select_b"),
                ],
            )
            return root, a, b

        def config(label: str, turn: str) -> RunConfig:
            return RunConfig(
                model=ScriptedModel(
                    [
                        [get_function_tool_call(f"select_{label}", "{}", call_id=f"pick-{turn}")],
                        [get_function_tool_call("check_status", "{}", call_id=f"check-{turn}")],
                        [get_text_message("done")],
                    ]
                ),
                tracing_disabled=True,
            )

        monkeypatch.setenv("OPENAI_DEFAULT_MODEL", "gpt-5.6-luna")
        root, _, b = graph()
        first = config("a", "one")
        state = (await Runner.run(root, "first", run_config=first)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=True)
        prior = await Runner.run(root, state, run_config=first)
        second = config("b", "two")
        paused = await Runner.run(
            root,
            prior.to_input_list() + [{"role": "user", "content": "second"}],
            context=prior.context_wrapper,
            run_config=second,
        )
        assert paused.interruptions[0].agent is b
        saved = paused.to_state().to_json()

        monkeypatch.delenv("OPENAI_DEFAULT_MODEL")
        root, a, b = graph()
        restored = await RunState.from_json(root, saved)
        (pending,) = restored.get_interruptions()
        assert pending.agent is b and calls == ["a"]
        restored.approve(pending)
        completed = await Runner.run(root, restored, run_config=second)
        assert completed.last_agent is b and calls == ["a", "b"]
        third = await Runner.run(
            root,
            completed.to_input_list() + [{"role": "user", "content": "third"}],
            context=completed.context_wrapper,
            run_config=config("a", "three"),
        )
        assert third.last_agent is a and third.final_output == "done"
        assert calls == ["a", "b", "a"]

    @pytest.mark.asyncio
    async def test_separate_agent_tools_can_share_a_leaf_call_id(self) -> None:
        calls: list[str] = []
        children = [
            RunConfig(
                model=ScriptedModel(
                    [
                        [get_function_tool_call("check_status", "{}", call_id="same")],
                        [get_text_message("checked")],
                    ]
                ),
                tracing_disabled=True,
            )
            for _ in range(2)
        ]

        def graph() -> tuple[Agent[Any], Agent[Any], Agent[Any]]:
            a = _status_desk(calls, "a", ModelSettings(temperature=0.1))
            b = _status_desk(calls, "b", ModelSettings(temperature=0.2))
            root = Agent(
                name="manager",
                tools=[
                    a.as_tool("ask_a", "Ask A.", run_config=children[0]),
                    b.as_tool("ask_b", "Ask B.", run_config=children[1]),
                ],
            )
            return root, a, b

        config = RunConfig(
            model=ScriptedModel(
                [
                    [
                        get_function_tool_call(
                            f"ask_{name}", '{"input":"status"}', call_id=f"outer-{name}"
                        )
                        for name in ("a", "b")
                    ],
                    [get_text_message("done")],
                ]
            ),
            tracing_disabled=True,
        )
        saved = (await Runner.run(graph()[0], "start", run_config=config)).to_state().to_json()
        root, a, b = graph()
        restored = await RunState.from_json(root, saved)
        pending = restored.get_interruptions()
        assert {id(item.agent) for item in pending} == {id(a), id(b)}
        for item in pending:
            if item.agent is b:
                restored.approve(item)
            else:
                restored.reject(item)
        restored = await RunState.from_string(root, restored.to_string())
        result = await Runner.run(root, restored, run_config=config)
        assert result.last_agent is root and result.final_output == "done"
        assert calls == ["b"]

    @pytest.mark.asyncio
    async def test_approved_transfer_moved_into_input_history(self) -> None:
        calls: list[str] = []

        def flatten(data: HandoffInputData) -> HandoffInputData:
            assert isinstance(data.input_history, tuple)
            items = tuple(
                item.to_input_item() for item in data.new_items if item.type != "tool_approval_item"
            )
            return data.clone(input_history=(*data.input_history, *items), new_items=())

        def graph() -> tuple[Agent[Any], Agent[Any]]:
            a = _status_desk(calls, "a", ModelSettings(temperature=0.1))
            b = _status_desk(calls, "b", ModelSettings(temperature=0.2))
            a.handoffs = [handoff(b, tool_name_override="switch", input_filter=flatten)]
            b.handoffs = [handoff(a, tool_name_override="switch", input_filter=flatten)]
            root = Agent(
                name="root",
                handoffs=[
                    handoff(a, tool_name_override="pick", input_filter=flatten),
                    handoff(b, tool_name_override="other", input_filter=flatten),
                ],
            )
            return root, a

        config = RunConfig(
            model=ScriptedModel(
                [
                    [get_function_tool_call("pick", "{}", call_id="pick")],
                    [get_function_tool_call("switch", "{}", call_id="to-b")],
                    [
                        get_function_tool_call("check_status", "{}", call_id="b"),
                        get_function_tool_call("switch", "{}", call_id="back"),
                    ],
                    [get_function_tool_call("check_status", "{}", call_id="a")],
                    [get_text_message("done")],
                ]
            ),
            tracing_disabled=True,
        )
        root, a = graph()
        state = (
            await Runner.run(root, [{"role": "user", "content": "start"}], run_config=config)
        ).to_state()
        state.approve(state.get_interruptions()[0])
        paused = await Runner.run(root, state, run_config=config)
        assert paused.last_agent is a and calls == ["b"]
        saved = paused.to_state()
        saved.approve(saved.get_interruptions()[0])
        root, a = graph()
        restored = await RunState.from_json(root, saved.to_json())
        result = await Runner.run(root, restored, run_config=config)
        assert result.last_agent is a and calls == ["b", "a"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("shared_tool", [False, True])
    async def test_sticky_approval_before_this_runs_first_handoff(
        self, monkeypatch: pytest.MonkeyPatch, shared_tool: bool
    ) -> None:
        calls: list[str] = []

        @tool(needs_approval=True)
        def confirm() -> str:
            calls.append("root")
            return "ok"

        def graph() -> tuple[Agent[Any], Agent[Any]]:
            a = _status_desk(calls, "a", get_default_model_settings())
            b = _status_desk(
                calls, "b", ModelSettings(reasoning=Reasoning(effort="low"), verbosity="low")
            )
            if not shared_tool:
                b.tools = []
            return Agent(
                name="root",
                tools=[confirm],
                handoffs=[
                    handoff(a, tool_name_override="pick"),
                    handoff(b, tool_name_override="other"),
                ],
            ), a

        config = RunConfig(
            model=ScriptedModel(
                [
                    [get_function_tool_call("pick", "{}", call_id="pick")],
                    [get_function_tool_call("check_status", "{}", call_id="a")],
                    [get_text_message("done")],
                    [get_function_tool_call("confirm", "{}", call_id="confirm")],
                    [get_function_tool_call("pick", "{}", call_id="again")],
                    [get_function_tool_call("check_status", "{}", call_id="second")],
                    [get_text_message("done")],
                ]
            ),
            tracing_disabled=True,
        )
        monkeypatch.setenv("OPENAI_DEFAULT_MODEL", "gpt-5.6-luna")
        root, _ = graph()
        state = (await Runner.run(root, "start", run_config=config)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=True)
        prior = await Runner.run(root, state, run_config=config)
        paused = await Runner.run(
            root,
            prior.to_input_list() + [{"role": "user", "content": "next"}],
            context=prior.context_wrapper,
            run_config=config,
        )
        assert paused.last_agent is root
        saved = paused.to_state().to_json()
        monkeypatch.delenv("OPENAI_DEFAULT_MODEL")
        root, a = graph()
        if shared_tool:
            # Input text alone cannot authorize a choice between the two owners.
            with pytest.raises(UserError, match="ambiguous handoff destination"):
                await RunState.from_json(root, saved)
            assert calls == ["a"]
            return
        restored = await RunState.from_json(root, saved)
        restored.approve(restored.get_interruptions()[0])
        result = await Runner.run(root, restored, run_config=config)
        assert result.last_agent is a and calls == ["a", "root", "a"]
        assert not result.interruptions

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("same_target", "reuse"), [(True, False), (True, True), (False, False)]
    )
    async def test_conditional_child_routes_publish_approvals_only_on_success(
        self, same_target: bool, reuse: bool
    ) -> None:
        calls: list[str] = []

        @tool(needs_approval=True)
        def confirm() -> str:
            calls.append("root")
            return "ok"

        def graph() -> tuple[Agent[Any], Agent[Any]]:
            a = _status_desk(calls, "a", ModelSettings(temperature=0.1))
            b = _status_desk(calls, "b", ModelSettings(temperature=0.2))
            child = Agent(
                name="child",
                handoffs=[
                    handoff(a, tool_name_override="route", is_enabled=lambda ctx, agent: True),
                    handoff(
                        a if same_target else b,
                        tool_name_override="route",
                        tool_description_override="Alternative",
                        is_enabled=lambda ctx, agent: False,
                    ),
                    handoff(b, tool_name_override="other"),
                ],
            )
            child_config = RunConfig(
                model=ScriptedModel(
                    [
                        [get_function_tool_call("route", "{}", call_id="route")],
                        [get_function_tool_call("check_status", "{}", call_id="status")],
                        [get_text_message("checked")],
                    ]
                ),
                tracing_disabled=True,
            )
            ask = child.as_tool("ask", "Ask the desk.", run_config=child_config)
            return Agent(name="root", tools=[confirm, ask]), a

        config = RunConfig(
            model=ScriptedModel(
                [
                    [get_function_tool_call("confirm", "{}", call_id="old")],
                    [get_function_tool_call("ask", '{"input":"ok"}', call_id="ask")],
                    [get_text_message("done")],
                ]
            ),
            tracing_disabled=True,
        )
        root, _ = graph()
        state = (await Runner.run(root, "start", context={}, run_config=config)).to_state()
        (previous,) = state.get_interruptions()
        state.approve(previous, always_approve=True)
        paused = await Runner.run(root, state, run_config=config)
        saved = paused.to_state().to_json()
        root, a = graph()
        wrapper: RunContextWrapper[Any] = RunContextWrapper(context={})
        wrapper.usage.requests = 17

        def rebuild_child(data: Mapping[str, Any]) -> Any:
            # Another operation records a decision before the child finishes restoring.
            if reuse:
                wrapper.reject_tool(previous, rejection_message="keep")
            return data

        if same_target:
            restored = await RunState.from_json(
                root, saved, context_override=wrapper, context_deserializer=rebuild_child
            )
            if reuse:
                assert restored._context is not wrapper
                assert wrapper.get_rejection_message("confirm", "old") == "keep"
                assert wrapper.usage.requests == 17
            else:
                assert restored._context is wrapper
            (pending,) = restored.get_interruptions()
            assert pending.agent is a
            restored.approve(pending)
            result = await Runner.run(root, restored, run_config=config)
            assert result.last_agent is root and calls == ["root", "a"]
            return

        wrapper.reject_tool(previous, rejection_message="keep")
        with pytest.raises(UserError, match="ambiguous handoff destination"):
            await RunState.from_json(root, saved, context_override=wrapper)
        follow_up = RunConfig(
            model=ScriptedModel(
                [
                    [get_function_tool_call("confirm", "{}", call_id="new")],
                    [get_text_message("done")],
                ]
            ),
            tracing_disabled=True,
        )
        assert wrapper.usage.requests == 17
        assert wrapper.get_rejection_message("confirm", "old") == "keep"
        fresh = await Runner.run(root, "next", context=wrapper, run_config=follow_up)
        assert fresh.interruptions and calls == ["root"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("unlisted", [False, True])
    async def test_approval_after_custom_router(self, unlisted: bool) -> None:
        events: list[str] = []

        def graph(*, fixed: bool = False) -> tuple[Agent[Any], Agent[Any]]:
            a = _status_desk(events, "a", ModelSettings())
            b = _status_desk(events, "b", ModelSettings())
            a.model = "gpt-5.4-mini"
            b.model = "gpt-5.6-luna"
            router = Agent(
                name="router",
                handoffs=[
                    handoff(a, tool_name_override="pick_a"),
                    handoff(b, tool_name_override="pick_b"),
                ],
            )

            async def choose(ctx: RunContextWrapper[Any], args: str) -> Agent[Any]:
                events.append("route")
                if unlisted:
                    c = _status_desk(events, "c", ModelSettings())
                    return Agent(name="router", handoffs=[handoff(c, tool_name_override="pick_a")])
                return router

            route = Handoff(
                tool_name="route",
                tool_description="Select a router.",
                input_json_schema={"type": "object", "properties": {}},
                on_invoke_handoff=choose,
                agent_name="router",
            )
            if fixed:
                route = handoff(router, tool_name_override="route")
            return Agent(
                name="root", handoffs=[route, handoff(router, tool_name_override="direct")]
            ), a

        root, a = graph()
        wrapper: RunContextWrapper[Any] = RunContextWrapper(context={})
        call = get_function_tool_call("check_status", "{}", call_id="check")
        if unlisted:
            # A prior decision can survive on the wrapper under the same provider call ID.
            prior = await Runner.run(
                a,
                "prior",
                context=wrapper,
                run_config=RunConfig(model=ScriptedModel([[call]]), tracing_disabled=True),
            )
            wrapper.approve_tool(prior.interruptions[0])

        config = RunConfig(
            model=ScriptedModel(
                [
                    [get_function_tool_call("route", "{}", call_id="route")],
                    [get_function_tool_call("pick_a", "{}", call_id="pick")],
                    [call],
                    [get_text_message("done")],
                ]
            ),
            tracing_disabled=True,
        )
        state = (await Runner.run(root, "start", context=wrapper, run_config=config)).to_state()
        (pending,) = state.get_interruptions()
        if unlisted:
            assert pending.agent is not a
            state.reject(pending)
            with pytest.raises(UserError, match="ambiguous handoff destination"):
                state.to_json()
            assert events == ["route"]
            return

        assert pending.agent is a
        state.approve(pending)
        saved = state.to_json()

        def deserialize(data: Any) -> Any:
            events.append("deserialize")
            return data

        with pytest.raises(UserError, match="ambiguous handoff destination"):
            await RunState.from_json(graph()[0], saved, context_deserializer=deserialize)
        assert events == ["route"]

        # Only the application knows that this route always selected the listed router.
        root, owner = graph(fixed=True)
        restored = await RunState.from_json(root, saved)
        result = await Runner.run(root, restored, run_config=config)
        assert result.last_agent is owner
        assert result.final_output == "done"
        assert events == ["route", "a"]

    @pytest.mark.asyncio
    async def test_unproven_approval_owner_rejected_before_restore(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[str] = []

        def graph() -> Agent[Any]:
            a = _status_desk(events, "a", get_default_model_settings())
            b = _status_desk(
                events, "b", ModelSettings(reasoning=Reasoning(effort="low"), verbosity="low")
            )

            async def choose(ctx: RunContextWrapper[Any], args: str) -> Agent[Any]:
                events.append("choose")
                return a

            route = Handoff(
                tool_name="route",
                tool_description="Select a desk.",
                input_json_schema={"type": "object", "properties": {}},
                on_invoke_handoff=choose,
                agent_name="desk",
            )
            return Agent(
                name="root",
                handoffs=[
                    route,
                    handoff(a, tool_name_override="a"),
                    handoff(b, tool_name_override="b"),
                ],
            )

        monkeypatch.setenv("OPENAI_DEFAULT_MODEL", "gpt-5.6-luna")
        model = ScriptedModel(
            [
                [get_function_tool_call("route", "{}", call_id="route")],
                [get_function_tool_call("check_status", "{}", call_id="status")],
            ]
        )
        result = await Runner.run(
            graph(),
            "Check status",
            context={},
            run_config=RunConfig(model=model, tracing_disabled=True),
        )
        state = result.to_state()
        state.approve(state.get_interruptions()[0])
        saved = state.to_string()

        def deserialize(data: Any) -> Any:
            events.append("deserialize")
            return data

        monkeypatch.delenv("OPENAI_DEFAULT_MODEL")
        with pytest.raises(UserError, match="ambiguous handoff destination"):
            await RunState.from_string(graph(), saved, context_deserializer=deserialize)
        assert events == ["choose"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("source", "selected", "released_key"),
        [
            ("implicit", "a", "desk#2"),
            ("edited", "a", "desk"),
            ("helper", "a", "desk#2"),
            ("helper", "b", "desk"),
            ("resolved", "a", "desk"),
            ("same_source", "a", "desk"),
            ("run_override", "b", "desk"),
            ("independent", "a", "desk#2"),
            ("shared_base", "a", "desk"),
            ("reassigned", "a", "desk"),
            ("distinct", "a", "desk"),
        ],
    )
    async def test_default_model_preserves_v030_approval_owner(
        self, monkeypatch: pytest.MonkeyPatch, source: str, selected: str, released_key: str
    ) -> None:
        monkeypatch.delenv("OPENAI_DEFAULT_MODEL", raising=False)
        calls: list[str] = []

        def desk(label: str, settings: ModelSettings | None = None) -> Agent[Any]:
            @tool(needs_approval=True)
            def check_status() -> str:
                calls.append(label)
                return label

            if settings is None:
                return Agent(name="desk", tools=[check_status])
            return Agent(name="desk", tools=[check_status], model_settings=settings)

        defaults = get_default_model_settings()

        def graph() -> tuple[Agent[Any], Agent[Any]]:
            if source == "run_override":
                a = desk("a", defaults)
            elif source in ("helper", "resolved", "independent", "shared_base", "same_source"):
                a = desk("a", get_default_model_settings())
            elif source in ("reassigned", "distinct"):
                base = ModelSettings(reasoning=Reasoning(effort="medium"))
                settings = base.resolve(get_default_model_settings())
                if source == "reassigned":
                    settings.reasoning = Reasoning(effort="high")
                a = desk("a", settings)
            else:
                a = desk("a")

            if source == "edited":
                b = desk("b")
                # The released writer sorted integer and float assignments differently.
                a.model_settings.temperature = 0
                b.model_settings.temperature = 0.0
                b.model_settings.verbosity = "high"
            elif source in ("resolved", "same_source"):
                settings = (
                    a.model_settings if source == "same_source" else get_default_model_settings()
                )
                b = desk("b", settings.resolve(ModelSettings(verbosity="medium")))
            elif source == "shared_base":
                b = desk("b", ModelSettings(reasoning=Reasoning(effort="xhigh"), verbosity="low"))
            else:
                b = desk("b", ModelSettings(reasoning=Reasoning(effort="low"), verbosity="low"))
            if source == "distinct":
                a.instructions = "first"
                b.instructions = "second"
            root = Agent(
                name="root",
                handoffs=[
                    handoff(a, tool_name_override="select_a"),
                    handoff(b, tool_name_override="select_b"),
                ],
            )
            if source in ("independent", "shared_base", "same_source"):
                base = (
                    b.model_settings
                    if source == "shared_base"
                    else ModelSettings(reasoning=Reasoning(effort="medium"))
                )
                override = (
                    a.model_settings if source == "same_source" else get_default_model_settings()
                )
                root.model_settings = base.resolve(override)
                assert root.model_settings.reasoning is not None
                assert root.model_settings.reasoning == base.reasoning
                root.model_settings.reasoning.effort = "low" if source == "shared_base" else "high"
                if source == "shared_base":
                    assert b.model_settings.reasoning == Reasoning(effort="xhigh")
            return root, a if selected == "a" else b

        root, owner = graph()
        model = ScriptedModel(
            [
                [get_function_tool_call(f"select_{selected}", "{}")],
                [get_function_tool_call("check_status", "{}", call_id="status1")],
                [get_text_message("done")],
            ]
        )
        config = RunConfig(
            model=model, model_settings=defaults if source == "run_override" else None
        )
        paused = await Runner.run(root, "Check status", run_config=config)
        assert paused.interruptions[0].agent is owner
        snapshot = paused.to_state().to_json()
        # Compare with v0.30.0 before a round trip can mask matching writer and reader errors.
        current = snapshot["current_agent"]
        assert current.get("identity", current["name"]) == released_key
        assert snapshot["tool_use_tracker"][released_key] == ["check_status"]

        root, owner = graph()
        root.handoffs.reverse()
        state = await RunState.from_json(root, snapshot)
        (approval,) = state.get_interruptions()
        assert approval.agent is owner
        assert not calls
        state.approve(approval)
        resumed = await Runner.run(root, state, run_config=config)
        assert resumed.last_agent is owner
        assert calls == [selected]
        assert resumed.final_output == "done"
        if source == "helper" and selected == "a":
            assert model.calls[1].model_settings == ModelSettings(verbosity="low")
            assert model.calls[2].model_settings == ModelSettings(verbosity="low")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "source", ["implicit", "pinned", "helper", "helper_override", "nested_edit", "shared"]
    )
    async def test_rejects_ambiguous_default_model_approval(
        self, monkeypatch: pytest.MonkeyPatch, source: str
    ) -> None:
        if source == "pinned":
            monkeypatch.setenv("OPENAI_DEFAULT_MODEL", "gpt-5.6-luna")
        else:
            monkeypatch.delenv("OPENAI_DEFAULT_MODEL", raising=False)
        calls: list[str] = []

        def destination(label: str, settings: ModelSettings | None) -> Agent[Any]:
            @tool(needs_approval=True)
            def check_status() -> str:
                calls.append(label)
                return label

            if settings is None:
                return Agent(name="desk", tools=[check_status])
            return Agent(name="desk", tools=[check_status], model_settings=settings)

        def graph(*, reverse: bool, released: bool = False) -> Agent[Any]:
            a: ModelSettings | None = ModelSettings(
                reasoning=Reasoning(effort="none"), verbosity="low"
            )
            b = ModelSettings(reasoning=Reasoning(effort="none"), verbosity="low")
            root_settings = ModelSettings()
            if source in ("nested_edit", "shared"):
                b.reasoning = Reasoning(effort="low")
                if released:
                    a.reasoning = Reasoning(effort="high")
                else:
                    defaults = get_default_model_settings()
                    base = ModelSettings(reasoning=Reasoning(effort="medium"))
                    overlay = base.resolve(defaults)
                    assert overlay.reasoning is not None
                    overlay.reasoning.effort = "high"
                    if source == "shared":
                        # The released overlay also changed the helper's original reasoning.
                        root_settings = overlay
                        a = defaults
                    else:
                        a = overlay
            elif not released:
                a = (
                    get_default_model_settings()
                    if source in ("helper", "helper_override")
                    else None
                )
                if source == "helper_override":
                    b = ModelSettings(reasoning=Reasoning(effort="low")).resolve(
                        get_default_model_settings()
                    )
            routes = [
                handoff(destination("A", a), tool_name_override="select_a"),
                handoff(destination("B", b), tool_name_override="select_b"),
            ]
            return Agent(
                name="root",
                model_settings=root_settings,
                handoffs=routes[::-1] if reverse else routes,
            )

        async def pause(root: Agent[Any]) -> RunState[Any]:
            model = ScriptedModel(
                [
                    [get_function_tool_call("select_a", "{}")],
                    [get_function_tool_call("check_status", "{}", call_id="status1")],
                ]
            )
            result = await Runner.run(root, "Check status", run_config=RunConfig(model=model))
            assert result.interruptions
            return result.to_state()

        # Recreate the v0.30.0 values with explicit settings. The snapshot omits their source.
        for reverse in (False, True):
            saved = (await pause(graph(reverse=reverse, released=True))).to_string()
            with pytest.raises(UserError, match="cannot distinguish same-name agents"):
                await RunState.from_string(graph(reverse=not reverse), saved)

        state = await pause(graph(reverse=False))
        with pytest.raises(UserError, match="unique agent names"):
            state.to_json()
        assert not calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize("helper_override", [False, True])
    async def test_in_memory_resume_keeps_mixed_default_owners(
        self, monkeypatch: pytest.MonkeyPatch, helper_override: bool
    ) -> None:
        # A client-managed sandbox exposes whether resume reopened the original session.
        from tests.sandbox._runtime_fakes import _FakeClient, _FakeSession, _sandbox_run_config

        monkeypatch.delenv("OPENAI_DEFAULT_MODEL", raising=False)
        calls: list[str] = []

        @tool(needs_approval=True)
        def check_status() -> str:
            calls.append("checked")
            return "ok"

        if helper_override:
            owner = SandboxAgent(
                name="desk", tools=[check_status], model_settings=get_default_model_settings()
            )
            base = ModelSettings(reasoning=Reasoning(effort="low"))
            settings = base.resolve(get_default_model_settings())
        else:
            owner = SandboxAgent(name="desk", tools=[check_status])
            settings = ModelSettings(reasoning=Reasoning(effort="none"), verbosity="low")
        other = SandboxAgent(name="desk", tools=[check_status], model_settings=settings)
        root = Agent(
            name="root",
            handoffs=[
                handoff(owner, tool_name_override="select_a"),
                handoff(other, tool_name_override="select_b"),
            ],
        )
        original = _FakeSession(Manifest())
        config = _sandbox_run_config(_FakeClient(original))
        config.model = ScriptedModel(
            [
                [get_function_tool_call("select_a", "{}")],
                [get_function_tool_call("check_status", "{}", call_id="status1")],
            ]
        )
        paused = await Runner.run(root, "Check status", run_config=config)
        state = paused.to_state()
        (approval,) = state.get_interruptions()
        assert approval.agent is owner
        before = state.get_tool_use_tracker_snapshot()
        assert ["check_status"] in before.values()

        root.handoffs.reverse()
        state.approve(approval)
        client = _FakeClient(_FakeSession(Manifest()))
        config = _sandbox_run_config(client)
        config.model = ScriptedModel([[get_text_message("done")]])
        resumed = await Runner.run(root, state, run_config=config)

        assert resumed.last_agent is owner
        assert calls == ["checked"]
        assert client.resume_state is not None
        assert client.resume_state.session_id == original.state.session_id
        assert client.create_kwargs is None
        assert resumed.to_state().get_tool_use_tracker_snapshot().keys() == before.keys()

    def test_identity_preserves_model_setting_sources(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_DEFAULT_MODEL", "gpt-4.1")
        configured = Agent(name="desk")
        monkeypatch.delenv("OPENAI_DEFAULT_MODEL")
        implicit = Agent(name="desk").clone()
        original_reasoning = implicit.model_settings.reasoning
        implicit.model_settings.max_tokens = 42
        other = Agent(
            name="desk",
            model_settings=ModelSettings(reasoning=Reasoning(effort="low"), max_tokens=42),
        )
        configured.model_settings.max_tokens = 42

        def first(agent: Agent[Any]) -> Agent[Any]:
            return _build_agent_identity_map(Agent(name="root", handoffs=[agent, other]))["desk"]

        assert first(configured) is configured
        monkeypatch.setenv("OPENAI_DEFAULT_MODEL", "gpt-4.1")
        assert first(implicit) is other
        assert implicit.model_settings.reasoning is original_reasoning
        implicit.model_settings.reasoning = None
        assert first(implicit) is implicit

    def test_helper_identity_respects_explicit_reasoning_and_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("OPENAI_DEFAULT_MODEL", raising=False)
        settings = get_default_model_settings()
        settings.reasoning = None
        pinned = get_default_model_settings("gpt-6-luna")
        monkeypatch.setenv("OPENAI_DEFAULT_MODEL", "gpt-6-luna")
        configured = get_default_model_settings()
        monkeypatch.delenv("OPENAI_DEFAULT_MODEL")
        other = Agent(
            name="desk",
            model_settings=ModelSettings(reasoning=Reasoning(effort="low"), verbosity="low"),
        )
        for fixed in (settings, pinned, configured, ModelSettings(verbosity="low")):
            owner = Agent(name="desk", model_settings=fixed)
            root = Agent(name="root", handoffs=[other, owner])
            assert _build_agent_identity_map(root)["desk"] is owner

        # An override from the helper used to replace the base effort, even though it now omits it.
        low = ModelSettings(reasoning=Reasoning(effort="low"))
        resolved = low.resolve(get_default_model_settings())
        assert resolved.reasoning == low.reasoning
        fixed_owner = Agent(name="desk", model_settings=get_default_model_settings().resolve(low))
        root = Agent(name="root", handoffs=[fixed_owner, other])
        assert _build_agent_identity_map(root)["desk"] is fixed_owner

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("nested", "approve"),
        [(False, True), (True, True), (True, False)],
        ids=["direct", "nested-approve", "nested-reject"],
    )
    async def test_custom_handoff_restores_pending_approval(
        self, nested: bool, approve: bool
    ) -> None:
        events: list[str] = []

        @function_tool(needs_approval=True)
        def acknowledge() -> str:
            events.append("acknowledged")
            return "received"

        support = Agent(name="support", model=ScriptedModel())
        billing_model = ScriptedModel(
            [
                [get_function_tool_call("acknowledge", "{}", call_id="ticket-42")],
                [get_text_message("done")],
            ]
        )
        billing = Agent(name="billing", tools=[acknowledge], model=billing_model)

        async def choose(_ctx: RunContextWrapper[Any], args: str) -> Agent[Any]:
            events.append("routed")
            return billing if json.loads(args)["billing"] else support

        route = Handoff(
            tool_name="route",
            tool_description="Route a ticket.",
            input_json_schema={
                "type": "object",
                "properties": {"billing": {"type": "boolean"}},
                "required": ["billing"],
                "additionalProperties": False,
            },
            on_invoke_handoff=choose,
            agent_name="routing",
            target_agents=[support, billing],
        )
        desk = Agent(
            name="desk",
            handoffs=[route],
            model=ScriptedModel(
                [[get_function_tool_call("route", '{"billing":true}', call_id="route-1")]]
            ),
        )
        root = desk
        if nested:
            desk_tool = desk.as_tool(
                tool_name="ask_desk",
                tool_description="Route a ticket.",
                failure_error_function=None,
            )
            call = get_function_tool_call("ask_desk", '{"input":"ticket 42"}', call_id="desk-1")
            root = Agent(
                name="manager",
                tools=[desk_tool],
                model=ScriptedModel([[call], [get_text_message("done")]]),
            )

        paused = await Runner.run(root, "Route ticket 42 to billing.")
        saved = paused.to_state().to_string()
        route.target_agents = [billing, support]
        restored = await RunState.from_string(root, saved)
        (pending,) = restored.get_interruptions()
        assert pending.agent is billing
        assert pending.call_id == "ticket-42"
        assert events == ["routed"]

        if approve:
            restored.approve(pending)
        else:
            restored.reject(pending)
        resumed = await Runner.run(root, restored)
        assert resumed.final_output == "done"
        assert not resumed.interruptions
        billing_model.assert_complete()
        assert events == (["routed", "acknowledged"] if approve else ["routed"])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("case", ["direct", "child-only-conflict", "accepted-response"])
    async def test_declared_handoff_owner_rejected_before_context_restore(
        self, case: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[str] = []

        @tool(needs_approval=True)
        def confirm() -> str:
            events.append("confirmed")
            return "ok"

        first = Agent(
            name="Worker",
            tools=[confirm],
            model=ScriptedModel([[get_function_tool_call("confirm", "{}", call_id="ticket")]]),
        )
        second = Agent(name="Worker", tools=[confirm], model=ScriptedModel())

        async def choose(_ctx: RunContextWrapper[Any], _args: str) -> Agent[Any]:
            events.append("routed")
            return first

        route = Handoff(
            tool_name="route",
            tool_description="Route a ticket.",
            input_json_schema={"type": "object", "properties": {}},
            on_invoke_handoff=choose,
            agent_name="routing",
            target_agents=[first, second],
        )
        desk = Agent(
            name="Desk",
            handoffs=[route],
            model=ScriptedModel([[get_function_tool_call("route", "{}")]]),
        )
        root = desk
        if case == "child-only-conflict":
            # Fixed routes pin both IDs in the parent, but the child's IDs depend on the list.
            async def enabled(_ctx: RunContextWrapper[Any], _agent: Agent[Any]) -> bool:
                events.append("discovery")
                return True

            root = Agent(
                name="Manager",
                handoffs=[
                    handoff(first, tool_name_override="one"),
                    handoff(second, tool_name_override="two"),
                ],
                tools=[desk.as_tool("ask", "Ask desk.", is_enabled=enabled)],
                model=ScriptedModel([[get_function_tool_call("ask", '{"input":"go"}')]]),
            )
        if case == "accepted-response":

            class FailAfterResponse(RunHooks[Any]):
                async def on_llm_end(
                    self,
                    context: RunContextWrapper[Any],
                    agent: Agent[Any],
                    response: ModelResponse,
                ) -> None:
                    raise RuntimeError("after response")

            stream = Runner.run_streamed(root, "Route.", auto_previous_response_id=True)
            async for event in stream.stream_events():
                if event.type == "agent_updated_stream_event" and event.new_agent is first:
                    stream.cancel(mode="after_turn")
            interrupted = stream.to_state()
            interrupted.add_input("Confirm.")
            with pytest.raises(RuntimeError, match="after response"):
                await Runner.run(root, interrupted, hooks=FailAfterResponse())
            assert not interrupted.get_interruptions()
            with pytest.raises(UserError, match="declared handoff"):
                interrupted.to_string()
            return

        state = (await Runner.run(root, "Confirm.", context={})).to_state()
        (question,) = state.get_interruptions()
        assert question.agent is first
        with pytest.raises(UserError, match="declared handoff"):
            state.to_string()
        # Reproduce the original writer with the real allocator and nested serialization.
        with monkeypatch.context() as writer:
            writer.setattr("agents.run_state._has_unsafe_declared_handoffs", lambda *_: False)
            saved = state.to_string()
        events.clear()
        route.target_agents = [second, first]
        wrapper: RunContextWrapper[Any] = RunContextWrapper(context={})
        wrapper.reject_tool(question, rejection_message="keep")
        usage = wrapper.usage

        def deserialize(_data: Any) -> RunContextWrapper[Any]:
            events.append("deserialize")
            return wrapper

        with pytest.raises(UserError, match="declared handoff"):
            await RunState.from_string(root, saved, context_override=wrapper)
        with pytest.raises(UserError, match="declared handoff"):
            await RunState.from_json(root, json.loads(saved), context_deserializer=deserialize)
        assert wrapper.get_rejection_message("confirm", "ticket") == "keep"
        assert wrapper.usage is usage
        assert events == []

    @pytest.mark.asyncio
    async def test_declared_targets_preserve_fixed_tool_and_handoff_keys(self) -> None:
        @tool(needs_approval=True)
        def confirm() -> str:
            return "ok"

        first = Agent(name="Worker", model=ScriptedModel())
        second = Agent(name="Worker", model=ScriptedModel())

        async def choose(_ctx: RunContextWrapper[Any], _args: str) -> Agent[Any]:
            return first

        route = Handoff(
            tool_name="route",
            tool_description="Route a ticket.",
            input_json_schema={"type": "object", "properties": {}},
            on_invoke_handoff=choose,
            agent_name="routing",
            target_agents=[first, first],
        )
        root = Agent(
            name="Desk",
            handoffs=[route, first],
            tools=[confirm, second.as_tool("ask", "Ask.")],
            model=ScriptedModel([[get_function_tool_call("confirm", "{}")]]),
        )
        state = (await Runner.run(root, "Confirm.")).to_state()
        saved = state.to_string()
        restored = await RunState.from_string(root, saved)
        assert restored.get_interruptions()[0].agent is root
        for target in (
            second,
            Agent(name="Worker#2"),
            Agent(name="Branch", handoffs=[Agent(name="Worker", instructions="Different")]),
        ):
            route.target_agents = [target]
            with pytest.raises(UserError, match="declared handoff"):
                state.to_json()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("distinct", [False, True], ids=["tied", "distinct"])
    async def test_completed_custom_handoff_on_reordered_targets(self, distinct: bool) -> None:
        selections: list[str] = []

        def graph(reverse: bool) -> tuple[Agent[Any], Agent[Any], ScriptedModel, ScriptedModel]:
            selected_model = ScriptedModel([[get_text_message("selected")]])
            other_model = ScriptedModel([[get_text_message("other")]])
            selected = Agent(
                name="support", model=selected_model, instructions="Billing" if distinct else None
            )
            other = Agent(name="support", model=other_model)
            # The unselected targets remain indistinguishable even in the successful case.
            targets = [other, selected, Agent(name="support", model=ScriptedModel())]
            if reverse:
                targets[0], targets[1] = targets[1], targets[0]

            async def choose(_ctx: RunContextWrapper[Any], _args: str) -> Agent[Any]:
                selections.append("route")
                return selected

            route = Handoff(
                tool_name="route",
                tool_description="Route a ticket.",
                input_json_schema={"type": "object", "properties": {}},
                on_invoke_handoff=choose,
                agent_name="router",
                input_filter=remove_all_tools,
                target_agents=targets,
            )
            source = Agent(
                name="desk",
                model=ScriptedModel([[get_function_tool_call("route", "{}", call_id="route-1")]]),
                handoffs=[route],
            )
            return source, selected, selected_model, other_model

        source, selected, first_model, _ = graph(False)
        stream = Runner.run_streamed(source, "help")
        async for event in stream.stream_events():
            if event.type == "agent_updated_stream_event" and event.new_agent is selected:
                stream.cancel(mode="after_turn")
        assert stream.last_agent is selected
        assert not first_model.calls
        saved = stream.to_state().to_string()

        rebuilt, destination, selected_model, other_model = graph(True)
        if distinct:
            state = await RunState.from_string(rebuilt, saved)
            payload = state.to_json()
            # This checkpoint uses only fields already supported by schema 1.25.
            payload["$schemaVersion"] = "1.25"
            restored = await RunState.from_json(rebuilt, payload)
            result = await Runner.run(rebuilt, restored)
            assert result.last_agent is destination
            assert result.final_output == "selected"
            assert len(selected_model.calls) == 1
        else:
            with pytest.raises(UserError, match="ambiguous handoff destination"):
                await RunState.from_string(rebuilt, saved)
            assert not selected_model.calls
        assert not other_model.calls
        assert selections == ["route"]

    @pytest.mark.asyncio
    async def test_unique_name_noncopyable_model_survives_pause_save_restore(self) -> None:
        @dataclass(eq=False)
        class ResourceModel(ScriptedModel):
            resource: object = field(default_factory=threading.Lock)

            def __post_init__(self) -> None:
                super().__init__(
                    [[get_function_tool_call("approval_tool", "{}", call_id="call_resource")]]
                )

        calls: list[str] = []

        @function_tool(needs_approval=True)
        def approval_tool() -> str:
            calls.append("approved")
            return "completed"

        agent = Agent(
            name="unique",
            model=ResourceModel(),
            tools=[approval_tool],
            tool_use_behavior="stop_on_first_tool",
        )
        run_config = RunConfig(tracing_disabled=True)
        paused = await Runner.run(agent, "start", run_config=run_config)
        assert len(paused.interruptions) == 1
        assert calls == []

        snapshot = paused.to_state().to_string()
        restored = await RunState.from_string(agent, snapshot)
        interruptions = restored.get_interruptions()
        assert len(interruptions) == 1
        assert interruptions[0].agent is agent
        restored.approve(interruptions[0])

        resumed = await Runner.run(agent, restored, run_config=run_config)
        assert resumed.final_output == "completed"
        assert resumed.interruptions == []
        assert calls == ["approved"]

    @pytest.mark.asyncio
    async def test_from_json_restores_duplicate_name_current_agent_by_identity(self):
        """Duplicate agent names should round-trip through the serialized identity key."""
        context: RunContextWrapper[dict[str, str]] = RunContextWrapper(context={})
        second = Agent(name="duplicate")
        first = Agent(name="duplicate", handoffs=[second])
        second.handoffs = [first]
        state = make_state(first, context=context, original_input="input1", max_turns=2)
        state._current_agent = second

        json_data = state.to_json()
        assert json_data["current_agent"] == {"name": "duplicate", "identity": "duplicate#2"}

        restored = await RunState.from_json(first, json_data)
        assert restored._current_agent is second

    def test_build_agent_identity_map_avoids_literal_suffix_collisions(self) -> None:
        """Literal `#<n>` names should not collide with generated duplicate identities."""
        first = Agent(name="sandbox")
        literal_suffix = Agent(name="sandbox#2")
        second = Agent(name="sandbox")
        first.handoffs = [literal_suffix, second]
        literal_suffix.handoffs = [first, second]
        second.handoffs = [first, literal_suffix]

        identity_map = _build_agent_identity_map(first)

        assert identity_map == {
            "sandbox": first,
            "sandbox#2": literal_suffix,
            "sandbox#3": second,
        }

    def test_build_agent_identity_map_is_stable_across_reordered_duplicate_agents(self) -> None:
        """Duplicate-name identities should not change when reachable order changes."""

        @function_tool(name_override="alpha_tool")
        def alpha_tool() -> str:
            return "alpha"

        @function_tool(name_override="beta_tool")
        def beta_tool() -> str:
            return "beta"

        def _identity_for(
            identity_map: Mapping[str, Agent[Any]],
            target: Agent[Any],
        ) -> str:
            return next(identity for identity, agent in identity_map.items() if agent is target)

        first_alpha = Agent(name="sandbox", instructions="Alpha", tools=[alpha_tool])
        first_beta = Agent(name="sandbox", instructions="Beta", tools=[beta_tool])
        first_root = Agent(name="triage", handoffs=[first_beta, first_alpha])
        first_alpha.handoffs = [first_root]
        first_beta.handoffs = [first_root]

        second_alpha = Agent(name="sandbox", instructions="Alpha", tools=[alpha_tool])
        second_beta = Agent(name="sandbox", instructions="Beta", tools=[beta_tool])
        second_root = Agent(name="triage", handoffs=[second_alpha, second_beta])
        second_alpha.handoffs = [second_root]
        second_beta.handoffs = [second_root]

        first_identity_map = _build_agent_identity_map(first_root)
        second_identity_map = _build_agent_identity_map(second_root)

        assert _identity_for(first_identity_map, first_alpha) == _identity_for(
            second_identity_map, second_alpha
        )
        assert _identity_for(first_identity_map, first_beta) == _identity_for(
            second_identity_map, second_beta
        )

    @pytest.mark.asyncio
    async def test_from_json_restores_duplicate_name_current_agent_with_reordered_graph(self):
        """Restore should keep the same logical duplicate agent after graph reordering."""

        @function_tool(name_override="alpha_tool")
        def alpha_tool() -> str:
            return "alpha"

        @function_tool(name_override="beta_tool")
        def beta_tool() -> str:
            return "beta"

        context: RunContextWrapper[dict[str, str]] = RunContextWrapper(context={})
        first_alpha = Agent(name="sandbox", instructions="Alpha", tools=[alpha_tool])
        first_beta = Agent(name="sandbox", instructions="Beta", tools=[beta_tool])
        first_root = Agent(name="triage", handoffs=[first_beta, first_alpha])
        first_alpha.handoffs = [first_root]
        first_beta.handoffs = [first_root]

        state = make_state(first_root, context=context, original_input="input1", max_turns=2)
        state._current_agent = first_beta
        json_data = state.to_json()

        restored_alpha = Agent(name="sandbox", instructions="Alpha", tools=[alpha_tool])
        restored_beta = Agent(name="sandbox", instructions="Beta", tools=[beta_tool])
        restored_root = Agent(name="triage", handoffs=[restored_alpha, restored_beta])
        restored_alpha.handoffs = [restored_root]
        restored_beta.handoffs = [restored_root]

        restored = await RunState.from_json(restored_root, json_data)
        assert restored._current_agent is restored_beta

    @pytest.mark.asyncio
    async def test_from_json_restores_bare_duplicate_name_current_agent_via_identity_map(self):
        """Bare duplicate names should resolve through the identity map, not traversal order."""
        context: RunContextWrapper[dict[str, str]] = RunContextWrapper(context={})
        first = Agent(name="duplicate", instructions="zeta")
        second = Agent(name="duplicate", instructions="alpha")
        root = Agent(name="triage", handoffs=[first, second])
        first.handoffs = [root]
        second.handoffs = [root]

        state = make_state(root, context=context, original_input="input1", max_turns=2)
        state._current_agent = second

        json_data = state.to_json()
        assert json_data["current_agent"] == {"name": "duplicate"}

        restored = await RunState.from_json(root, json_data)
        assert restored._current_agent is second

    @pytest.mark.asyncio
    async def test_from_json_restores_falsy_current_agent_via_identity_map(self):
        class FalsyAgent(Agent[Any]):
            def __bool__(self) -> bool:
                return False

        context: RunContextWrapper[dict[str, str]] = RunContextWrapper(context={})
        first = Agent(name="duplicate", instructions="zeta")
        second = FalsyAgent(name="duplicate", instructions="alpha")
        root = Agent(name="triage", handoffs=[first, second])
        first.handoffs = [root]
        second.handoffs = [root]

        state = make_state(root, context=context, original_input="input1", max_turns=2)
        state._current_agent = second

        json_data = state.to_json()
        assert json_data["current_agent"] == {
            "name": "duplicate",
            "identity": "duplicate#2",
        }

        restored = await RunState.from_json(root, json_data)
        assert restored._current_agent is second

    def test_build_agent_identity_map_uses_tool_use_behavior_for_duplicate_names(self) -> None:
        """Duplicate-name identities should stay stable when only tool_use_behavior differs."""

        def _identity_for(
            identity_map: Mapping[str, Agent[Any]],
            target: Agent[Any],
        ) -> str:
            return next(identity for identity, agent in identity_map.items() if agent is target)

        first_default = Agent(
            name="sandbox",
            instructions="Shared instructions.",
            tool_use_behavior="run_llm_again",
        )
        first_stop = Agent(
            name="sandbox",
            instructions="Shared instructions.",
            tool_use_behavior="stop_on_first_tool",
        )
        first_root = Agent(name="triage", handoffs=[first_default, first_stop])
        first_default.handoffs = [first_root]
        first_stop.handoffs = [first_root]

        second_default = Agent(
            name="sandbox",
            instructions="Shared instructions.",
            tool_use_behavior="run_llm_again",
        )
        second_stop = Agent(
            name="sandbox",
            instructions="Shared instructions.",
            tool_use_behavior="stop_on_first_tool",
        )
        second_root = Agent(name="triage", handoffs=[second_stop, second_default])
        second_default.handoffs = [second_root]
        second_stop.handoffs = [second_root]

        first_identity_map = _build_agent_identity_map(first_root)
        second_identity_map = _build_agent_identity_map(second_root)

        assert _identity_for(first_identity_map, first_default) == _identity_for(
            second_identity_map, second_default
        )
        assert _identity_for(first_identity_map, first_stop) == _identity_for(
            second_identity_map, second_stop
        )

    def test_capability_identity_uses_config_but_not_bound_session(self) -> None:
        """Capability identity should consider config and ignore bound sessions."""

        first_alpha_capability = _IdentityCapability(setting="alpha")
        first_beta_capability = _IdentityCapability(setting="beta")
        first_alpha_capability.bind(
            scripted_sandbox_session(manifest=Manifest(root="/workspace/first-alpha"))
        )
        first_beta_capability.bind(
            scripted_sandbox_session(manifest=Manifest(root="/workspace/first-beta"))
        )

        second_alpha_capability = _IdentityCapability(setting="alpha")
        second_beta_capability = _IdentityCapability(setting="beta")
        second_alpha_capability.bind(
            scripted_sandbox_session(manifest=Manifest(root="/workspace/second-alpha"))
        )
        second_beta_capability.bind(
            scripted_sandbox_session(manifest=Manifest(root="/workspace/second-beta"))
        )

        first_alpha_signature = _capability_identity_signature(first_alpha_capability)
        first_beta_signature = _capability_identity_signature(first_beta_capability)
        second_alpha_signature = _capability_identity_signature(second_alpha_capability)
        second_beta_signature = _capability_identity_signature(second_beta_capability)

        assert first_alpha_signature == second_alpha_signature
        assert first_beta_signature == second_beta_signature
        assert first_alpha_signature != first_beta_signature

    @pytest.mark.asyncio
    async def test_from_json_restores_duplicate_name_current_agent_when_tool_use_behavior_differs(
        self,
    ) -> None:
        """Duplicate-name restore should stay stable when tool_use_behavior is the only delta."""
        context: RunContextWrapper[dict[str, str]] = RunContextWrapper(context={})
        first_default = Agent(
            name="sandbox",
            instructions="Shared instructions.",
            tool_use_behavior="run_llm_again",
        )
        first_stop = Agent(
            name="sandbox",
            instructions="Shared instructions.",
            tool_use_behavior="stop_on_first_tool",
        )
        first_root = Agent(name="triage", handoffs=[first_default, first_stop])
        first_default.handoffs = [first_root]
        first_stop.handoffs = [first_root]

        state = make_state(first_root, context=context, original_input="input1", max_turns=2)
        state._current_agent = first_stop
        json_data = state.to_json()

        restored_default = Agent(
            name="sandbox",
            instructions="Shared instructions.",
            tool_use_behavior="run_llm_again",
        )
        restored_stop = Agent(
            name="sandbox",
            instructions="Shared instructions.",
            tool_use_behavior="stop_on_first_tool",
        )
        restored_root = Agent(name="triage", handoffs=[restored_stop, restored_default])
        restored_default.handoffs = [restored_root]
        restored_stop.handoffs = [restored_root]

        restored = await RunState.from_json(restored_root, json_data)
        assert restored._current_agent is restored_stop

    @pytest.mark.asyncio
    async def test_from_json_rejects_missing_saved_duplicate_identity(self):
        """Identity-aware snapshots should fail when the saved duplicate no longer exists."""
        context: RunContextWrapper[dict[str, str]] = RunContextWrapper(context={})
        second = Agent(name="duplicate", instructions="Second")
        first = Agent(name="duplicate", instructions="First", handoffs=[second])
        second.handoffs = [first]
        state = make_state(first, context=context, original_input="input1", max_turns=2)
        state._current_agent = second

        json_data = state.to_json()
        restored_root = Agent(name="duplicate", instructions="First")

        with pytest.raises(UserError, match="agent identity"):
            await RunState.from_json(restored_root, json_data)

    @pytest.mark.asyncio
    async def test_result_to_state_preserves_duplicate_name_root_and_owned_state(self):
        """RunResult.to_state should keep the root graph while preserving the active duplicate."""

        @function_tool(name_override="approval_tool", needs_approval=True)
        def approval_tool() -> str:
            return "approved"

        first_model = ScriptedModel()
        second_model = ScriptedModel()
        first = Agent(name="duplicate", model=first_model)
        second = Agent(
            name="duplicate",
            model=second_model,
            tools=[approval_tool],
            model_settings=ModelSettings(tool_choice="required"),
        )
        first.handoffs = [second]
        second.handoffs = [first]

        first_model.extend([[get_handoff_tool_call(second)]])
        second_model.extend(
            [[get_function_tool_call("approval_tool", json.dumps({}), call_id="call_approval")]]
        )

        result = await Runner.run(first, "start")
        assert result.interruptions

        state = result.to_state()
        assert state._starting_agent is first
        assert state._current_agent is second

        json_data = state.to_json()
        assert json_data["current_agent"] == {"name": "duplicate", "identity": "duplicate#2"}
        assert json_data["tool_use_tracker"]["duplicate#2"] == ["approval_tool"]
        assert json_data["current_step"] is not None
        assert json_data["current_step"]["data"]["interruptions"][0]["agent"] == {
            "name": "duplicate",
            "identity": "duplicate#2",
        }

        approval_tool_items = [
            item
            for item in json_data["generated_items"]
            if item["type"] == "tool_call_item"
            and item["raw_item"].get("call_id") == "call_approval"
        ]
        assert len(approval_tool_items) == 1
        assert approval_tool_items[0]["agent"] == {
            "name": "duplicate",
            "identity": "duplicate#2",
        }
        assert approval_tool_items[0]["raw_item"] == {
            "arguments": "{}",
            "call_id": "call_approval",
            "id": "1",
            "name": "approval_tool",
            "type": "function_call",
        }

        restored = await RunState.from_json(first, json_data)
        assert restored._starting_agent is first
        assert restored._current_agent is second
        assert restored.get_interruptions()[0].agent is second
        assert any(
            isinstance(item, ToolCallItem)
            and item.agent is second
            and getattr(item.raw_item, "call_id", None) == "call_approval"
            for item in restored._generated_items
        )


class TestBuildAgentMap:
    """Test agent map building for handoff resolution."""

    def test_build_agent_map_collects_agents_without_looping(self):
        """Test that buildAgentMap handles circular handoff references."""
        agent_a = Agent(name="AgentA")
        agent_b = Agent(name="AgentB")

        # Create a cycle A -> B -> A.
        agent_a.handoffs = [agent_b]
        agent_b.handoffs = [agent_a]

        agent_map = _build_agent_map(agent_a)

        assert agent_map.get("AgentA") is not None
        assert agent_map.get("AgentB") is not None
        assert agent_map.get("AgentA").name == agent_a.name  # type: ignore[union-attr]
        assert agent_map.get("AgentB").name == agent_b.name  # type: ignore[union-attr]
        assert sorted(agent_map.keys()) == ["AgentA", "AgentB"]

    def test_build_agent_map_handles_complex_handoff_graphs(self):
        """Test that buildAgentMap handles complex handoff graphs."""
        agent_a = Agent(name="A")
        agent_b = Agent(name="B")
        agent_c = Agent(name="C")
        agent_d = Agent(name="D")

        # Create a graph: A -> B, C; B -> D; C -> D.
        agent_a.handoffs = [agent_b, agent_c]
        agent_b.handoffs = [agent_d]
        agent_c.handoffs = [agent_d]

        agent_map = _build_agent_map(agent_a)

        assert len(agent_map) == 4
        assert all(agent_map.get(name) is not None for name in ["A", "B", "C", "D"])

    def test_build_agent_map_handles_handoff_objects(self):
        """Test that buildAgentMap resolves handoff() objects via weak references."""
        agent_a = Agent(name="AgentA")
        agent_b = Agent(name="AgentB")
        agent_a.handoffs = [handoff(agent_b)]

        agent_map = _build_agent_map(agent_a)

        assert sorted(agent_map.keys()) == ["AgentA", "AgentB"]

    def test_build_agent_map_supports_legacy_handoff_agent_attribute(self):
        """Test that buildAgentMap keeps legacy custom handoffs with `.agent` targets working."""
        agent_a = Agent(name="AgentA")
        agent_b = Agent(name="AgentB")

        class LegacyHandoff(Handoff):
            def __init__(self, target: Agent[Any]):
                # Legacy custom handoff shape supported only for backward compatibility.
                self.agent = target
                self.agent_name = target.name
                self.name = "legacy_handoff"

        agent_a.handoffs = [LegacyHandoff(agent_b)]

        agent_map = _build_agent_map(agent_a)

        assert sorted(agent_map.keys()) == ["AgentA", "AgentB"]

    def test_build_agent_map_supports_legacy_non_handoff_agent_wrapper(self):
        """Test that buildAgentMap supports legacy non-Handoff wrappers with `.agent` targets."""
        agent_a = Agent(name="AgentA")
        agent_b = Agent(name="AgentB")

        class LegacyWrapper:
            def __init__(self, target: Agent[Any]):
                self.agent = target

        agent_a.handoffs = [LegacyWrapper(agent_b)]  # type: ignore[list-item]

        agent_map = _build_agent_map(agent_a)

        assert sorted(agent_map.keys()) == ["AgentA", "AgentB"]

    def test_build_agent_map_skips_unresolved_handoff_objects(self):
        """Test that buildAgentMap skips custom handoffs without target agent references."""
        agent_a = Agent(name="AgentA")
        agent_b = Agent(name="AgentB")

        async def _invoke_handoff(_ctx: RunContextWrapper[Any], _input: str) -> Agent[Any]:
            return agent_b

        detached_handoff = Handoff(
            tool_name="transfer_to_agent_b",
            tool_description="Transfer to AgentB.",
            input_json_schema={},
            on_invoke_handoff=_invoke_handoff,
            agent_name=agent_b.name,
        )
        agent_a.handoffs = [detached_handoff]

        agent_map = _build_agent_map(agent_a)

        assert sorted(agent_map.keys()) == ["AgentA"]


class TestDeserializeHelpers:
    @pytest.mark.asyncio
    async def test_serialization_uses_duplicate_identities_for_handoff_and_output_guardrails(self):
        """Duplicate-name item ownership should round-trip with identity keys."""
        first = Agent(name="duplicate")
        second = Agent(name="duplicate")
        third = Agent(name="duplicate")
        first.handoffs = [second, third]
        second.handoffs = [third]
        third.handoffs = [first]

        context: RunContextWrapper[dict[str, str]] = RunContextWrapper(context={})
        state = make_state(first, context=context, original_input="test handoff", max_turns=2)
        state._current_agent = second
        state._generated_items = [
            HandoffOutputItem(
                agent=second,
                raw_item={"type": "handoff_output", "status": "completed"},  # type: ignore[arg-type]
                source_agent=second,
                target_agent=third,
            )
        ]

        output_guardrail = OutputGuardrail(
            guardrail_function=lambda _ctx, _agent, _output: GuardrailFunctionOutput(
                output_info={"guardrail": "ok"},
                tripwire_triggered=False,
            ),
            name="duplicate_output_guardrail",
        )
        state._output_guardrail_results = [
            OutputGuardrailResult(
                guardrail=output_guardrail,
                agent_output="done",
                agent=third,
                output=GuardrailFunctionOutput(
                    output_info={"guardrail": "ok"},
                    tripwire_triggered=False,
                ),
            )
        ]

        json_data = state.to_json()
        item_data = json_data["generated_items"][0]
        assert item_data["agent"] == {"name": "duplicate", "identity": "duplicate#2"}
        assert item_data["source_agent"] == {"name": "duplicate", "identity": "duplicate#2"}
        assert item_data["target_agent"] == {"name": "duplicate", "identity": "duplicate#3"}
        assert json_data["output_guardrail_results"][0]["agent"] == {
            "name": "duplicate",
            "identity": "duplicate#3",
        }

        restored = await RunState.from_json(first, json_data)
        restored_item = cast(HandoffOutputItem, restored._generated_items[0])
        assert restored_item.agent is second
        assert restored_item.source_agent is second
        assert restored_item.target_agent is third
        assert restored._output_guardrail_results[0].agent is third
