"""Agent graph identities and durable RunState ownership across save and restore."""

import asyncio
import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from openai.types.responses import ResponseCustomToolCall
from openai.types.responses.response_output_item import McpApprovalRequest

from agents import (
    Agent,
    AgentHooks,
    ApplyPatchTool,
    CustomTool,
    Handoff,
    HostedMCPTool,
    MCPToolApprovalFunctionResult,
    MCPToolApprovalRequest,
    ModelBehaviorError,
    ModelResponse,
    ModelSettings,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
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
from agents.items import HandoffOutputItem, ToolCallItem
from agents.sandbox import Manifest
from agents.sandbox.capabilities.capability import Capability
from agents.testing import ScriptedModel, scripted_sandbox_session
from agents.tool import function_tool

from .test_responses import get_function_tool_call, get_handoff_tool_call, get_text_message
from .utils.factories import make_run_state as make_state
from .utils.hitl import RecordingEditor


class _IdentityCapability(Capability):
    type: str = "identity"
    setting: str

    def __init__(self, *, setting: str) -> None:
        super().__init__(type="identity", **cast(Any, {"setting": setting}))


class TestRunState:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("nested", "approve", "names"),
        [
            pytest.param(False, True, "unique", id="direct"),
            pytest.param(True, True, "unique", id="nested-approve"),
            pytest.param(True, False, "unique", id="nested-reject"),
            pytest.param(False, True, "distinct", id="same-name-distinct-instructions"),
            pytest.param(False, True, "mixed", id="fixed-and-declared"),
            pytest.param(False, True, "mixed-tied", id="ambiguous-fixed-and-declared"),
            pytest.param(False, True, "aliases", id="both-declared-targets-also-fixed"),
            pytest.param(False, True, "tied", id="ambiguous"),
            pytest.param(False, True, "accepted", id="before-approval-classification"),
            pytest.param(True, True, "tied", id="nested-ambiguous"),
            pytest.param(True, True, "hooks", id="nested-ambiguous-hooks"),
        ],
    )
    async def test_custom_handoff_restores_pending_approval(
        self, nested: bool, approve: bool, names: str
    ) -> None:
        events: list[str] = []

        @tool(needs_approval=True)
        def acknowledge() -> str:
            events.append("acknowledged")
            return "received"

        @tool(name_override="acknowledge", needs_approval=True)
        def acknowledge_support() -> str:
            events.append("support")
            return "support"

        support = Agent(
            name="support" if names == "unique" else "billing",
            instructions="Support" if names in ("distinct", "mixed") else None,
            tools=[acknowledge_support],
            model=ScriptedModel(),
        )
        billing_model = ScriptedModel(
            [
                [get_function_tool_call("acknowledge", "{}", call_id="ticket-42")],
                [get_text_message("done")],
            ]
        )
        billing = Agent(name="billing", tools=[acknowledge], model=billing_model)

        if names == "mixed":
            billing.instructions = "Billing"
        if names == "hooks":
            support.hooks = AgentHooks()
            billing.hooks = AgentHooks()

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
            handoffs=[support, route] if names in ("mixed", "mixed-tied") else [route],
            model=ScriptedModel(
                [[get_function_tool_call("route", '{"billing":true}', call_id="route-1")]]
            ),
        )
        if names == "aliases":
            # A fixed path to each owner must not hide an ambiguous declaration.
            desk.handoffs = [support, handoff(billing, tool_name_override="fixed_billing"), route]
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
                # Only the outer graph also reaches support through a fixed handoff.
                handoffs=[support] if names in ("tied", "hooks") else [],
                tools=[desk_tool],
                model=ScriptedModel([[call], [get_text_message("done")]]),
            )

            if names == "tied":
                # A grandparent must not silently omit an unsafe child checkpoint.
                root = Agent(
                    name="front",
                    tools=[root.as_tool("ask_manager", "Ask the manager.")],
                    model=ScriptedModel(
                        [[get_function_tool_call("ask_manager", '{"input":"ticket 42"}')]]
                    ),
                )

        if names == "accepted":

            class FailAfterResponse(RunHooks[Any]):
                async def on_llm_end(
                    self,
                    context: RunContextWrapper[Any],
                    agent: Agent[Any],
                    response: ModelResponse,
                ) -> None:
                    raise RuntimeError("after response")

            stream = Runner.run_streamed(root, "Route ticket 42.", auto_previous_response_id=True)
            async for event in stream.stream_events():
                if event.type == "run_item_stream_event" and event.name == "handoff_occured":
                    stream.cancel(mode="after_turn")
            state = stream.to_state()
            state.add_input("Confirm the ticket.")
            with pytest.raises(RuntimeError, match="after response"):
                await Runner.run(root, state, hooks=FailAfterResponse())
            checkpoint = state.to_json()
            assert checkpoint["current_step"]["data"]["response_accepted"]
            assert checkpoint["current_step"]["data"]["interruptions"] == []
            route.target_agents = [billing, support]
            with pytest.raises(UserError, match="indistinguishable declared handoff"):
                await RunState.from_json(root, checkpoint)
            assert events == ["routed"]
            return

        paused = await Runner.run(root, "Route ticket 42 to billing.")
        assert paused.interruptions[0].agent is billing
        if names == "hooks":
            with pytest.raises(UserError, match="cannot distinguish same-name agents"):
                paused.to_state().to_string()
            return

        if nested and names == "tied":
            state = paused.to_state()
            with pytest.raises(UserError, match="indistinguishable declared handoff"):
                state.to_string()
            assert state.get_interruptions()[0].agent is billing
            assert events == ["routed"]
            return

        saved = paused.to_state().to_string()
        route.target_agents = [billing, support]
        override = RunContextWrapper(context={})
        override.reject_tool(paused.interruptions[0], rejection_message="Keep prior denial")
        if names in ("tied", "mixed-tied", "aliases"):
            with pytest.raises(UserError, match="indistinguishable declared handoff"):
                await RunState.from_string(root, saved, context_override=override)
            assert override.get_rejection_message("acknowledge", "ticket-42") == "Keep prior denial"
            assert events == ["routed"]
            return
        restored = await RunState.from_string(root, saved, context_override=override)
        assert restored._context is override
        assert override.get_rejection_message("acknowledge", "ticket-42") is None
        (pending,) = restored.get_interruptions()
        assert pending.agent is billing
        assert pending.call_id == "ticket-42"
        assert events == ["routed"]

        if approve:
            restored.approve(pending)
        else:
            restored.reject(pending)
        if names == "mixed":
            # Earlier checkpoints used the bare name for Billing even though Support was fixed.
            reference = {"name": "billing"}
            assert (
                json.loads(saved)["current_step"]["data"]["interruptions"][0]["agent"] == reference
            )
            approved = restored.to_json()
            assert approved["current_agent"] == reference
            assert approved["context"]["function_tool_approvals"][0]["agent"] == reference
            restored = await RunState.from_json(root, approved)
        resumed = await Runner.run(root, restored)
        assert resumed.final_output == "done"
        assert not resumed.interruptions
        billing_model.assert_complete()
        assert events == (["routed", "acknowledged"] if approve else ["routed"])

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
    @pytest.mark.parametrize(
        "decision", ["unchanged", "reject", "reaffirm", "parent-policy", "fresh-run", "resume"]
    )
    async def test_parent_decision_during_nested_restore(self, decision: str) -> None:
        calls: list[str] = []

        @tool(needs_approval=True)
        def confirm() -> str:
            calls.append("confirmed")
            return "confirmed"

        child = Agent(
            name="Child",
            tools=[confirm],
            model=ScriptedModel([[get_function_tool_call("confirm", "{}", call_id="child")]]),
        )
        route = handoff(child)
        route.target_agents = [child]
        desk = Agent(
            name="Desk",
            handoffs=[route],
            model=ScriptedModel([[get_handoff_tool_call(child, call_id="route")]]),
        )
        discovering = asyncio.Event()
        release = asyncio.Event()
        restoring = False

        async def enabled(ctx: RunContextWrapper[Any], _agent: Any) -> bool:
            if restoring and ctx is wrapper:
                # Finish restoration after the new run claims the wrapper, before its first call.
                release.set()
                await restore
            elif restoring:
                discovering.set()
                await release.wait()
            return True

        parent = Agent(
            name="Parent",
            tools=[confirm, desk.as_tool("ask", "Ask desk.", is_enabled=enabled)],
            mcp_config={"tool_needs_approval": True} if decision == "parent-policy" else {},
            model=ScriptedModel(
                [
                    [
                        get_function_tool_call("confirm", "{}", call_id="parent"),
                        get_function_tool_call("ask", '{"input":"go"}', call_id="ask"),
                    ]
                ]
            ),
        )
        state = (await Runner.run(parent, "Confirm.", context={})).to_state()
        questions = {item.call_id: item for item in state.get_interruptions()}
        assert set(questions) == {"parent", "child"}
        question = questions["parent"]
        wrapper: RunContextWrapper[Any] = RunContextWrapper(context={})
        if decision == "resume":
            state.reject(question)
            pending = await RunState.from_string(
                parent, state.to_string(), context_override=wrapper
            )
            state.approve(questions["child"])
        else:
            state.approve(question, always_approve=decision == "fresh-run")
            if decision in ("reject", "parent-policy"):
                wrapper.approve_tool(question)
            elif decision != "fresh-run":
                wrapper.reject_tool(question, rejection_message="denied")
        saved = state.to_string()

        restoring = True
        restore = asyncio.create_task(
            RunState.from_string(
                parent,
                saved,
                context_override=wrapper,
                context_deserializer=(
                    (lambda _: wrapper) if decision in ("reaffirm", "parent-policy") else None
                ),
            )
        )
        try:
            await asyncio.wait_for(discovering.wait(), timeout=5)
            if decision == "resume":
                child.model = ScriptedModel([[get_text_message("child done")]])
                parent.model = ScriptedModel([[get_text_message("done")]])
                pending.reject(next(q for q in pending.get_interruptions() if q.call_id == "child"))
                resumed = await asyncio.wait_for(Runner.run(parent, pending), timeout=5)
                assert restore.done()
                assert resumed.final_output == "done"
                assert calls == []
                return
            if decision == "fresh-run":
                parent.model = ScriptedModel(
                    [
                        [get_function_tool_call("confirm", "{}", call_id="fresh")],
                        [get_text_message("done")],
                    ]
                )
                fresh = await asyncio.wait_for(
                    Runner.run(parent, "Fresh.", context=wrapper), timeout=5
                )
                assert restore.done()
                assert calls == []
                assert [item.call_id for item in fresh.interruptions] == ["fresh"]
                return
            if decision != "unchanged":
                wrapper.reject_tool(question, rejection_message="denied")
        finally:
            release.set()
            restored = await restore

        assert wrapper.get_approval_status("confirm", "parent", current_invocation=question) is (
            decision == "unchanged"
        )
        if decision == "unchanged":
            assert restored._context is wrapper
        else:
            assert restored._context is not wrapper
            assert wrapper.get_rejection_message("confirm", "parent") == "denied"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reject_during_discovery", [False, True])
    async def test_failed_child_cannot_reset_shared_wrapper_before_sibling_restore(
        self, reject_during_discovery: bool
    ) -> None:
        wrapper: RunContextWrapper[Any] = RunContextWrapper(context={})
        restoring = False

        async def enabled(_ctx: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
            if restoring and agent.name == "First":
                if reject_during_discovery:
                    wrapper.reject_tool(first, rejection_message="denied")
                raise RuntimeError("Discovery failed.")
            return True

        @tool(needs_approval=True, is_enabled=enabled)
        def confirm() -> str:
            return "confirmed"

        def child(name: str) -> Agent[Any]:
            return Agent(
                name=name,
                tools=[confirm],
                model=ScriptedModel([[get_function_tool_call("confirm", "{}", call_id=name)]]),
            )

        route = handoff(Agent(name="Support"))
        route.target_agents = [Agent(name="Backup")]
        parent = Agent(
            name="Parent",
            handoffs=[route],
            tools=[
                child("First").as_tool("one", "Ask first."),
                child("Second").as_tool("two", "Ask second."),
            ],
            model=ScriptedModel(
                [
                    [
                        get_function_tool_call(name, '{"input":"go"}', call_id=name)
                        for name in ("one", "two")
                    ]
                ]
            ),
        )
        state = (await Runner.run(parent, "Confirm.", context={})).to_state()
        first, second = state.get_interruptions()
        assert first.call_id == "First"
        state.approve(second)
        saved = state.to_string()

        restoring = True
        restored = await RunState.from_string(
            parent, saved, context_override={}, context_deserializer=lambda _: wrapper
        )
        # The surviving child keeps its own approval even when it cannot claim the wrapper.
        actions = restored.to_json()["last_processed_response"]["functions"]
        survivor = next(action for action in actions if action["tool_call"]["call_id"] == "two")
        (approval,) = survivor["agent_run_state"]["context"]["function_tool_approvals"]
        assert approval["decision"]["approved"] == ["Second"]
        if reject_during_discovery:
            assert wrapper.get_rejection_message("confirm", "First") == "denied"
        assert wrapper.get_approval_status("confirm", "Second", current_invocation=second) is (
            None if reject_during_discovery else True
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tied", [True, False])
    async def test_legacy_nested_approval_with_unique_leaf(
        self, tied: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        calls: list[str] = []

        @tool(needs_approval=True)
        def confirm() -> str:
            calls.append("leaf")
            return "confirmed"

        def caller(name: str) -> ScriptedModel:
            return ScriptedModel(
                [
                    [get_function_tool_call(name, '{"input":"go"}', call_id=name)],
                    [get_text_message("done")],
                ]
            )

        leaf = Agent(
            name="leaf",
            tools=[confirm],
            model=ScriptedModel(
                [
                    [get_function_tool_call("confirm", "{}", call_id="leaf-1")],
                    [get_text_message("ok")],
                ]
            ),
        )
        leaf_tool = leaf.as_tool("ask_leaf", "Ask the leaf.")
        first = Agent(name="worker", model=ScriptedModel(), tools=[leaf_tool])
        second = Agent(
            name="worker",
            instructions=None if tied else "Second",
            model=caller("ask_leaf"),
            tools=[leaf_tool],
        )

        async def choose(_ctx: RunContextWrapper[Any], _args: str) -> Agent[Any]:
            return second

        route = Handoff(
            tool_name="route",
            tool_description="Choose a worker.",
            input_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
            on_invoke_handoff=choose,
            agent_name="route",
            target_agents=[first, second],
        )
        desk = Agent(
            name="desk",
            handoffs=[route],
            model=ScriptedModel([[get_function_tool_call("route", "{}")]]),
        )
        desk_tool = desk.as_tool("ask_desk", "Ask the desk.")
        root = Agent(name="manager", tools=[desk_tool], model=caller("ask_desk"))
        paused = await Runner.run(root, "confirm", context={})
        assert paused.interruptions[0].agent is leaf
        with monkeypatch.context() as writer:
            # Reproduce the earlier 1.26 writer, which did not check nested owners on save.
            writer.setattr("agents.run_state._approvals_requiring_child", lambda *_: [])
            saved = paused.to_state().to_string()
        assert json.loads(saved)["$schemaVersion"] == "1.26"

        wrapper: RunContextWrapper[Any] = RunContextWrapper(context={})
        wrapper.reject_tool(paused.interruptions[0], rejection_message="prior denial")
        if tied:
            with pytest.raises(UserError, match="indistinguishable declared handoff"):
                await RunState.from_string(root, saved, context_override=wrapper)
            with pytest.raises(UserError, match="indistinguishable declared handoff"):
                await RunState.from_string(root, saved, context_deserializer=lambda _: wrapper)
            assert wrapper.get_rejection_message("confirm", "leaf-1") == "prior denial"
            assert "Failed to deserialize nested agent" not in caplog.text
            assert not calls
            return

        # A restore that finishes during discovery must keep the shared wrapper it claimed.
        completed: list[RunState[Any, Any]] = []
        restoring = False

        async def enabled(_ctx: RunContextWrapper[Any], _agent: Any) -> bool:
            nonlocal restoring
            if not restoring:
                restoring = True
                completed.append(
                    await RunState.from_string(root, saved, context_deserializer=lambda _: wrapper)
                )
            return True

        desk_tool.is_enabled = enabled
        earlier = await RunState.from_string(root, saved, context_override=wrapper)
        (restored,) = completed
        assert earlier._context is not wrapper
        assert restored._context is wrapper
        assert wrapper.get_rejection_message("confirm", "leaf-1") is None
        restored.approve(restored.get_interruptions()[0])
        assert (await Runner.run(root, restored)).final_output == "done"
        assert calls == ["leaf"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "selection",
        ["disabled", "shadowed", "handoff", "missing-child", "failed-restore", "router"],
    )
    async def test_unselected_agent_tool_does_not_block_approval(
        self, selection: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        calls: list[str] = []

        @tool(needs_approval=True)
        def confirm() -> str:
            calls.append("active")
            return "confirmed"

        @tool(name_override="confirm", needs_approval=True)
        def unused_confirm() -> str:
            calls.append("unused")
            return "unused"

        route = handoff(Agent(name="Support"))
        route.target_agents = [
            Agent(name="Worker", tools=[unused_confirm], model=ScriptedModel()) for _ in range(2)
        ]
        unused = Agent(name="Desk", handoffs=[route], model=ScriptedModel())
        active = Agent(
            name="Worker",
            tools=[confirm],
            model=ScriptedModel(
                [[get_function_tool_call("confirm", "{}")], [get_text_message("ok")]]
            ),
        )
        disabled = selection in ("disabled", "router")
        unused_tool = unused.as_tool("ask", "Ask desk.", is_enabled=lambda ctx, agent: not disabled)
        active_tool = active.as_tool("ask", "Ask worker.")
        parent = Agent(
            name="Parent",
            tools=[active_tool, unused_tool] if disabled else [unused_tool, active_tool],
            model=ScriptedModel(
                [
                    [
                        get_function_tool_call(
                            "ask", '{"input":"confirm"}', call_id="private-call-id"
                        )
                    ],
                    [get_text_message("done")],
                ]
            ),
        )
        if selection == "router":
            # Both routes reach the same parent. Its fixed tool order survives reordering.
            parent.tools = [
                active_tool,
                route.target_agents[0].as_tool("ask", "Unused.", is_enabled=False),
            ]
            left = Agent(
                name="Left",
                handoffs=[parent],
                model=ScriptedModel([[get_handoff_tool_call(parent, call_id="parent-1")]]),
            )
            right = Agent(name="Right", handoffs=[parent], model=ScriptedModel())

            async def choose(_ctx: RunContextWrapper[Any], _args: str) -> Agent[Any]:
                return left

            upstream = Handoff(
                tool_name="route",
                tool_description="Route to the parent.",
                input_json_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                on_invoke_handoff=choose,
                agent_name=left.name,
                target_agents=[left, right],
            )
            parent = Agent(
                name="Router",
                handoffs=[upstream],
                model=ScriptedModel([[get_function_tool_call("route", "{}", call_id="route-1")]]),
            )
        if selection == "handoff":
            parent.tools = [unused_tool]
            parent.handoffs = [handoff(active, tool_name_override="pick")]
            parent.model = ScriptedModel([[get_function_tool_call("pick", "{}", call_id="pick-1")]])
        if selection in ("missing-child", "failed-restore"):
            paused = await Runner.run(
                parent, "Confirm.", context=object() if selection == "missing-child" else {}
            )
            (question,) = paused.interruptions
            wrapper: RunContextWrapper[Any] = RunContextWrapper(context={})
            wrapper.reject_tool(question, rejection_message="prior denial")
            serialized = False

            def serialize(_context: Any) -> Mapping[str, Any]:
                nonlocal serialized
                if serialized:
                    raise ValueError("Cannot save child context")
                serialized = True
                return {}

            def fail_child(_context: Any) -> Any:
                raise ValueError("Cannot restore child context")

            # The non-strict writer or reader can lose a child after handling the parent.
            caplog.clear()
            saved = paused.to_state().to_string(context_serializer=serialize)
            with pytest.raises(UserError, match="indistinguishable declared handoff"):
                await RunState.from_string(
                    parent, saved, context_override=wrapper, context_deserializer=fail_child
                )
            assert "private-call-id" not in caplog.text
            assert all("private-call-id" not in str(record.args) for record in caplog.records)
            assert wrapper.get_rejection_message("confirm", question.call_id) == "prior denial"
            assert not calls
            return

        paused = await Runner.run(parent, "Confirm.")
        saved = paused.to_state().to_string()
        if selection == "router":
            upstream.target_agents = [right, left]
        state = await RunState.from_string(parent, saved)
        (pending,) = state.get_interruptions()
        assert pending.agent is active
        state.approve(pending)
        if selection != "handoff":
            state = await RunState.from_string(parent, state.to_string())
        assert (await Runner.run(parent, state)).final_output == (
            "ok" if selection == "handoff" else "done"
        )
        assert calls == ["active"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("switch_before_start", [False, True])
    @pytest.mark.parametrize(
        "prior_call", [None, "namesake", "sibling", "native", "replay", "hosted"]
    )
    async def test_filtered_handoff_preserves_agent_tool_root(
        self, switch_before_start: bool, prior_call: str | None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []
        function_name = "apply_patch" if prior_call == "native" else "confirm"

        @tool(name_override=function_name, needs_approval=True)
        def confirm() -> str:
            calls.append("confirmed")
            return "ok"

        leaf = Agent(
            name="Leaf" if prior_call in (None, "sibling") else "Other",
            tools=[confirm],
            model=ScriptedModel(
                [
                    [get_function_tool_call(function_name, "{}", call_id="confirm")],
                    [get_text_message("ok")],
                ]
            ),
        )
        route = handoff(leaf, tool_name_override="confirm", input_filter=remove_all_tools)
        model = ScriptedModel()
        desk = Agent(name="Desk", handoffs=[route], model=model)
        transfer = get_function_tool_call("confirm", "{}", call_id="route")
        if prior_call == "native":
            # Only the later namesake records "apply_patch" under its raw function name.
            desk.tools.append(ApplyPatchTool(name="patcher", editor=RecordingEditor()))
            operation = json.dumps({"type": "update_file", "path": "safe.txt", "diff": "-a\n+b\n"})
            model.enqueue([get_function_tool_call("apply_patch", operation, call_id="patch")])
        elif prior_call == "hosted":

            def approve(request: MCPToolApprovalRequest) -> MCPToolApprovalFunctionResult:
                calls.append(request.data.name)
                return {"approve": True}

            desk.tools.append(
                HostedMCPTool(
                    tool_config={
                        "type": "mcp",
                        "server_label": "test_server",
                        "server_url": "https://example.com",
                        "require_approval": "always",
                    },
                    on_approval_request=approve,
                )
            )
            model.enqueue(
                [
                    McpApprovalRequest(
                        id="mcp_call",
                        type="mcp_approval_request",
                        name="read",
                        server_label="test_server",
                        arguments="{}",
                    )
                ]
            )
        if prior_call == "replay":
            # Deduplication drops the replay from history but can shift the tracker labels.
            async def edit(_context: Any, value: str) -> str:
                return value

            desk.tools.append(
                CustomTool(
                    name="edit",
                    description="Edit text.",
                    on_invoke_tool=edit,
                    format={"type": "text"},
                )
            )
            raw = ResponseCustomToolCall(
                type="custom_tool_call", name="edit", call_id="edit", input="text"
            )
            model.enqueue([raw])
            model.enqueue([raw.model_copy(), transfer])
        elif prior_call == "sibling":

            @tool
            def read() -> str:
                calls.append("read")
                return "filtered result"

            desk.tools.append(read)
            model.enqueue([get_function_tool_call("read", "{}", call_id="early"), transfer])
        else:
            model.enqueue([transfer])
        other = Agent(name="Other", tools=[confirm], handoffs=[desk], model=ScriptedModel())
        parent = Agent(
            name="Parent",
            tools=[
                other.as_tool(
                    "ask",
                    "Ask other.",
                    is_enabled=lambda ctx, agent: not ctx.context["desk"],
                    needs_approval=switch_before_start,
                ),
                desk.as_tool(
                    "ask",
                    "Ask desk.",
                    is_enabled=lambda ctx, agent: ctx.context["desk"],
                    needs_approval=switch_before_start,
                ),
            ],
            model=ScriptedModel(
                [
                    [get_function_tool_call("ask", '{"input":"go"}')],
                    [get_text_message("done")],
                ]
            ),
        )
        context = {"desk": not switch_before_start}
        state = (await Runner.run(parent, "Confirm.", context=context)).to_state()
        if switch_before_start:
            # The parent recorded Other, but Desk made the filtered handoff.
            state.approve(state.get_interruptions()[0])
            context["desk"] = True
            state = (await Runner.run(parent, state)).to_state()
        (question,) = state.get_interruptions()
        assert question.agent is leaf
        if switch_before_start:
            state.approve(question)
            # The earlier SDK persisted this selection without checking the child root.
            with monkeypatch.context() as writer:
                writer.setattr("agents.run_state._competing_agent_tool_roots", lambda _: {})
                saved = state.to_string()
            with pytest.raises(UserError, match="agent tool"):
                state.to_string()
        else:
            saved = state.to_string()

        with pytest.raises(UserError, match="agent tool"):
            await RunState.from_string(parent, saved, context_override={"desk": False})
        assert "filtered result" not in saved
        earlier_calls = ["read"] if prior_call in ("hosted", "sibling") else []
        assert calls == earlier_calls
        if switch_before_start:
            return

        restored = await RunState.from_string(parent, saved)
        restored.approve(restored.get_interruptions()[0])
        restored = await RunState.from_string(parent, restored.to_string())
        assert (await Runner.run(parent, restored)).final_output == "done"
        assert calls == [*earlier_calls, "confirmed"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("filtered", [False, True])
    async def test_handoff_sibling_cannot_execute_again_after_restore(self, filtered: bool) -> None:
        calls: list[str] = []

        @tool
        def read() -> str:
            calls.append("read")
            return "receipt"

        @tool(needs_approval=True)
        def confirm() -> str:
            calls.append("confirm")
            return "ok"

        earlier = get_function_tool_call("read", "{}", call_id="early")
        leaf = Agent(
            name="Leaf",
            tools=[read, confirm],
            model=ScriptedModel(
                [
                    [get_function_tool_call("confirm", "{}", call_id="confirm")],
                    [earlier.model_copy(), get_text_message("done")],
                ]
            ),
        )
        root = Agent(
            name="Desk",
            tools=[read],
            handoffs=[handoff(leaf, input_filter=remove_all_tools if filtered else None)],
            model=ScriptedModel([[earlier, get_handoff_tool_call(leaf, call_id="route")]]),
        )
        paused = await Runner.run(root, "Read and confirm.")
        saved = paused.to_state().to_string()
        restored = await RunState.from_string(root, saved)
        restored.approve(restored.get_interruptions()[0])
        if filtered:
            with pytest.raises(ModelBehaviorError, match="output was not committed"):
                await Runner.run(root, restored)
        else:
            assert (await Runner.run(root, restored)).final_output == "done"
        assert calls == ["read", "confirm"]

    @pytest.mark.asyncio
    async def test_reselected_agent_tool_cannot_claim_a_declared_alias(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []

        @tool(needs_approval=True)
        def confirm() -> str:
            calls.append("first")
            return "first"

        @tool(name_override="confirm", needs_approval=True)
        def other_confirm() -> str:
            calls.append("second")
            return "second"

        first = Agent(
            name="Worker",
            tools=[confirm],
            model=ScriptedModel([[get_function_tool_call("confirm", "{}")]]),
        )
        second = Agent(name="Worker", tools=[other_confirm], model=ScriptedModel())
        route = handoff(Agent(name="Support"))
        route.target_agents = [first, second]
        parent = Agent(
            name="Parent",
            handoffs=[route],
            tools=[
                first.as_tool(
                    "ask", "Ask first.", is_enabled=lambda ctx, agent: ctx.context["first"]
                ),
                second.as_tool(
                    "ask", "Ask second.", is_enabled=lambda ctx, agent: not ctx.context["first"]
                ),
            ],
            model=ScriptedModel([[get_function_tool_call("ask", '{"input":"confirm"}')]]),
        )
        paused = await Runner.run(parent, "Confirm.", context={"first": True})
        state = paused.to_state()
        (question,) = state.get_interruptions()
        assert question.agent is first
        state.approve(question)
        with monkeypatch.context() as writer:
            # The earlier writer saved the approved child under the same key as its sibling.
            writer.setattr("agents.run_state._approvals_requiring_child", lambda *_: [])
            writer.setattr("agents.run_state._competing_agent_tool_roots", lambda _: {})
            saved = state.to_string()
        with pytest.raises(UserError, match="indistinguishable declared handoff"):
            state.to_string()

        route.target_agents = [second, first]
        with pytest.raises(UserError, match="indistinguishable declared handoff"):
            await RunState.from_string(parent, saved, context_override={"first": False})
        assert not calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize("selection", ["same-name", "handoff", "shadowed", "parent-approval"])
    async def test_shared_leaf_does_not_prove_ownership_of_standing_approval(
        self, selection: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []

        @tool(needs_approval=True)
        def operate() -> str:
            calls.append("first")
            return "ok"

        @tool(name_override="operate", needs_approval=True)
        def other_operation() -> str:
            calls.append("second")
            return "ok"

        @tool(needs_approval=True)
        def confirm() -> str:
            calls.append("leaf")
            return "ok"

        leaf = Agent(
            name="Leaf",
            tools=[confirm],
            model=ScriptedModel(
                [
                    [get_function_tool_call("confirm", "{}", call_id="confirm")],
                    [get_text_message("ok")],
                ]
            ),
        )
        link = leaf.as_tool("leaf", "Ask leaf.")
        first = Agent(
            name="Worker",
            tools=[operate, link],
            model=ScriptedModel(
                [
                    [get_function_tool_call("operate", "{}", call_id="one")],
                    [get_function_tool_call("leaf", '{"input":"go"}', call_id="shared")],
                    [get_function_tool_call("operate", "{}", call_id="two")],
                    [get_text_message("ok")],
                ]
            ),
        )
        second = Agent(
            name="Worker",
            tools=[other_operation, link],
            model=ScriptedModel(
                [
                    [get_function_tool_call("operate", "{}", call_id="two")],
                    [get_text_message("ok")],
                ]
            ),
        )
        route = handoff(Agent(name="Support"))
        route.target_agents = [
            first,
            second,
            Agent(name="Leaf", tools=[confirm], model=ScriptedModel()),
        ]
        parent_approval = selection == "parent-approval"
        alternative = (
            Agent(name="Desk", handoffs=[second])
            if selection == "handoff" or parent_approval
            else second
        )
        parent = Agent(
            name="Parent",
            handoffs=[route],
            tools=[
                alternative.as_tool(
                    "ask",
                    "Ask second.",
                    is_enabled=lambda ctx, agent: not ctx.context["first"],
                    needs_approval=parent_approval,
                ),
                first.as_tool(
                    "ask",
                    "Ask first.",
                    needs_approval=parent_approval,
                    is_enabled=True
                    if selection == "shadowed"
                    else lambda ctx, agent: ctx.context["first"],
                ),
            ],
            model=ScriptedModel(
                [[get_function_tool_call("ask", '{"input":"go"}')], [get_text_message("done")]]
            ),
        )
        context = {"first": not parent_approval}
        state = (await Runner.run(parent, "Confirm.", context=context)).to_state()
        if parent_approval:
            # The parent call records Desk, but the child actually starts as Worker.
            state.approve(state.get_interruptions()[0])
            context["first"] = True
            state = (await Runner.run(parent, state)).to_state()
        (question,) = state.get_interruptions()
        assert question.agent is first
        state.approve(question, always_approve=True)
        state = (await Runner.run(parent, state)).to_state()
        (pending,) = state.get_interruptions()
        assert pending.agent is leaf
        wrapper: RunContextWrapper[Any] = RunContextWrapper(context={"first": False})
        if selection == "same-name" or parent_approval:
            # The earlier writer persisted the grant relative to the selected child root.
            with monkeypatch.context() as writer:
                writer.setattr("agents.run_state._competing_agent_tool_roots", lambda _: {})
                saved = state.to_string()
            with pytest.raises(UserError, match="agent tool"):
                state.to_string()
        else:
            saved = state.to_string()

        if selection != "shadowed":
            wrapper.reject_tool(pending, rejection_message="prior denial")
            with pytest.raises(UserError, match="agent tool"):
                await RunState.from_string(parent, saved, context_override=wrapper)
            assert wrapper.get_rejection_message("confirm", "confirm") == "prior denial"
            assert calls == ["first"]
            if selection == "same-name" or parent_approval:
                return
            wrapper.context["first"] = True

        # Keep the original selection when the other root is disabled or shadowed.
        restored = await RunState.from_string(parent, saved, context_override=wrapper)
        restored.approve(restored.get_interruptions()[0])
        assert (await Runner.run(parent, restored)).final_output == "done"
        assert calls == ["first", "leaf", "first"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("destination", ["literal", "fixed", "previously-fixed"])
    async def test_declared_literal_keeps_approval_separate_from_generated_suffix(
        self, destination: str
    ) -> None:
        calls: list[str] = []

        def worker(name: str) -> Agent[Any]:
            @tool(needs_approval=True)
            def confirm() -> str:
                calls.append(name)
                return "confirmed"

            return Agent(
                name=name,
                tools=[confirm],
                model=ScriptedModel(
                    [
                        [get_function_tool_call("confirm", "{}", call_id="confirm-1")],
                        [get_text_message("done")],
                    ]
                ),
            )

        fixed = worker("worker")
        literal = worker("worker#2")

        async def choose(_ctx: RunContextWrapper[Any], _args: str) -> Agent[Any]:
            return literal

        route = Handoff(
            tool_name="route",
            tool_description="Route the request.",
            input_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
            on_invoke_handoff=choose,
            agent_name="route",
            target_agents=[] if destination == "previously-fixed" else [literal],
        )
        literal_owner = destination == "literal"
        root = Agent(
            name="worker",
            handoffs=[handoff(fixed, tool_name_override="fixed"), route],
            model=ScriptedModel(
                [[get_function_tool_call("route" if literal_owner else "fixed", "{}")]]
            ),
        )
        paused = await Runner.run(root, "Confirm.")
        state = paused.to_state()
        state.approve(paused.interruptions[0])
        saved = state.to_json()

        if destination == "previously-fixed":
            # The old generated key now names a different agent. Never transfer the approval.
            assert saved["current_agent"] == {"name": "worker", "identity": "worker#2"}
            route.target_agents = [literal]
            with pytest.raises(UserError, match="agent identity"):
                await RunState.from_json(root, saved)
            return

        # Earlier writers reserved every literal name before allocating numbered identities.
        owner = literal if literal_owner else fixed
        reference = (
            {"name": "worker#2"} if literal_owner else {"name": "worker", "identity": "worker#3"}
        )
        assert saved["current_agent"] == reference
        assert saved["current_step"]["data"]["interruptions"][0]["agent"] == reference
        assert saved["context"]["function_tool_approvals"][0]["agent"] == reference
        restored = await RunState.from_json(root, saved)
        assert restored.get_interruptions()[0].agent is owner
        assert (await Runner.run(root, restored)).final_output == "done"
        assert calls == [owner.name]

        if literal_owner:
            # Removing the literal must not turn its bare name into a generated key.
            route.target_agents = []
            with pytest.raises(UserError, match="agent identity"):
                await RunState.from_json(root, saved)

    @pytest.mark.asyncio
    async def test_declarations_preserve_existing_agent_tool_identities(self) -> None:
        existing = Agent(name="Worker", instructions="Z")
        extra = Agent(name="Worker", instructions="A")
        route = handoff(Agent(name="Support"))
        root = Agent(
            name="Desk",
            handoffs=[route],
            tools=[existing.as_tool(tool_name="ask", tool_description="Ask the worker.")],
        )
        state = make_state(root, context=RunContextWrapper(context={}), original_input="ask")
        state._current_agent = existing
        route.target_agents = [extra]
        before = state.to_string()
        route.target_agents = [existing, extra]
        assert (await RunState.from_string(root, before))._current_agent is existing

        saved = state.to_json()
        assert saved["current_agent"] == {"name": "Worker", "identity": "Worker#2"}
        route.target_agents = [extra, existing]
        assert (await RunState.from_json(root, saved))._current_agent is existing
        route.target_agents = []
        with pytest.raises(UserError, match="agent identity"):
            await RunState.from_json(root, saved)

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
