"""Agent graph identities and durable RunState ownership across save and restore."""

import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from openai.types.shared.reasoning import Reasoning

from agents import (
    Agent,
    Handoff,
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
from agents.items import HandoffOutputItem, ModelResponse, ToolCallItem
from agents.models import get_default_model_settings
from agents.sandbox import Manifest, SandboxAgent
from agents.sandbox.capabilities.capability import Capability
from agents.testing import ScriptedModel, scripted_sandbox_session
from agents.tool import function_tool

from .test_responses import get_function_tool_call, get_handoff_tool_call, get_text_message
from .utils.factories import make_run_state as make_state


class _IdentityCapability(Capability):
    type: str = "identity"
    setting: str

    def __init__(self, *, setting: str) -> None:
        super().__init__(type="identity", **cast(Any, {"setting": setting}))


class TestRunState:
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
