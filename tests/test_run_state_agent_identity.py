"""Agent graph identities and durable RunState ownership across save and restore."""

import asyncio
import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest

from agents import (
    Agent,
    AgentHooks,
    Handoff,
    ModelSettings,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    RunState,
    ToolSearchTool,
    UserError,
    handoff,
    tool_namespace,
)
from agents._run_state_agent_identity import (
    _build_agent_identity_map,
    _build_agent_map,
    _capability_identity_signature,
)
from agents.guardrail import (
    GuardrailFunctionOutput,
    OutputGuardrail,
    OutputGuardrailResult,
    input_guardrail,
)
from agents.items import HandoffOutputItem, ToolApprovalItem, ToolCallItem, TResponseInputItem
from agents.sandbox import Manifest, MemoryGenerateConfig, SandboxAgent, SandboxRunConfig
from agents.sandbox.capabilities import Memory
from agents.sandbox.capabilities.capability import Capability
from agents.sandbox.entries import InContainerMountStrategy, RcloneMountPattern, S3Mount
from agents.sandbox.session.sandbox_session import SandboxSession
from agents.sandbox.session.sandbox_session_state import SandboxSessionState
from agents.sandbox.snapshot import (
    LocalSnapshotSpec,
    NoopSnapshot,
    RemoteSnapshotSpec,
    SnapshotBase,
    SnapshotSpec,
)
from agents.testing import ScriptedModel, scripted_sandbox_session
from agents.tool import FunctionTool, Tool, function_tool

from .sandbox._manifest_session import _FakeSession, _ManifestSessionClient
from .test_responses import get_function_tool_call, get_handoff_tool_call, get_text_message
from .utils.factories import make_run_state as make_state
from .utils.simple_session import SimpleListSession


class _IdentityCapability(Capability):
    type: str = "identity"
    setting: str

    def __init__(self, *, setting: str) -> None:
        super().__init__(type="identity", **cast(Any, {"setting": setting}))


class TestRunState:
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

    @pytest.mark.parametrize("nested", [True, False])
    def test_memory_worker_keys_preserve_namespaces_and_parent_routes(self, nested: bool) -> None:
        workers = [SandboxAgent(name="worker", capabilities=[Memory(read=None)]) for _ in range(2)]
        root: Agent[Any] = Agent(name="root")
        for label, worker in zip(("a", "b"), workers, strict=True):
            if nested:
                branch: Agent[Any] = Agent(name="branch", handoffs=[worker])
                root.handoffs.append(handoff(branch, tool_name_override=f"to_{label}"))
            else:
                root.tools.extend(
                    tool_namespace(
                        name=label, description="Work", tools=[worker.as_tool("delegate", "Work")]
                    )
                )
        keys = _build_agent_identity_map(root)
        root.tools.reverse()
        root.handoffs.reverse()
        restored = _build_agent_identity_map(root)
        assert len([key for key in keys if key.startswith("worker#memory-v1:")]) == 2
        for key, owner in keys.items():
            if owner.name == "worker":
                assert restored[key] is owner

    def test_shared_shortcut_does_not_hide_distinct_dispatchers(self) -> None:
        a: SandboxAgent[Any] = SandboxAgent(name="worker", capabilities=[Memory()])
        b: SandboxAgent[Any] = SandboxAgent(name="worker", capabilities=[Memory()])

        def router(left: Agent[Any], right: Agent[Any]) -> Agent[Any]:
            return Agent(
                name="dispatcher",
                handoffs=[
                    handoff(left, tool_name_override="via_a"),
                    handoff(right, tool_name_override="via_b"),
                    handoff(right, tool_name_override="via_a", is_enabled=False),
                ],
            )

        east, west = router(a, b), router(b, a)
        relay: Agent[Any] = Agent(
            name="relay",
            handoffs=[
                handoff(east, tool_name_override="east"),
                handoff(west, tool_name_override="west"),
            ],
        )
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                relay,
                handoff(
                    Agent(name="relay"), tool_name_override="transfer_to_relay", is_enabled=False
                ),
                handoff(east, tool_name_override="direct"),
                handoff(west, tool_name_override="direct", is_enabled=False),
            ],
        )
        before = _build_agent_identity_map(root)
        for parent in [root, relay, east, west]:
            parent.handoffs.reverse()
        after = _build_agent_identity_map(root)
        keys = [key for key in before if key.startswith("worker#memory-v1:")]
        assert len(keys) == 2
        assert all(before[key] is after[key] for key in keys)

    def test_memory_worker_routes_match_exposed_handoff_names(self) -> None:
        first: SandboxAgent[Any] = SandboxAgent(name="worker", capabilities=[Memory()])
        second: SandboxAgent[Any] = SandboxAgent(name="worker", capabilities=[Memory()])
        alternate = handoff(second, tool_name_override="worker")
        root: Agent[Any] = Agent(name="root", handoffs=[first, alternate])
        keys = _build_agent_identity_map(root)
        root.handoffs = [alternate, handoff(first)]
        restored = _build_agent_identity_map(root)
        assert all(restored[key] is owner for key, owner in keys.items())
        assert len([key for key in keys if key.startswith("worker#memory-v1:")]) == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("depth", [0, 2])
    async def test_ordinary_handoffs_distinguish_memory_dispatchers(self, depth: int) -> None:
        calls: list[str] = []
        workers = [
            handoff(
                SandboxAgent[Any](name="worker", capabilities=[Memory(read=None)]),
                tool_name_override=name,
            )
            for name in ("work_a", "work_b")
        ]

        def gateway(name: str) -> Agent[Any]:
            @function_tool(needs_approval=True)
            def check() -> str:
                calls.append(name)
                return name

            tail: Agent[Any] = Agent(name=name)
            for _ in range(depth):
                tail = Agent(name="bridge", handoffs=[tail])
            return Agent(
                name="gateway",
                model=ScriptedModel([[get_function_tool_call("check", "{}", call_id="check")]]),
                tools=[check],
                tool_use_behavior="stop_on_first_tool",
                handoffs=[*workers, tail, Agent(name="unused"), Agent(name="unused")],
            )

        east, west = gateway("east"), gateway("west")
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(east, tool_name_override="route"),
                handoff(west, tool_name_override="route", is_enabled=False),
            ],
            model=ScriptedModel([[get_handoff_tool_call(east, "route", call_id="go")]]),
        )
        config = RunConfig(tracing_disabled=True)
        result = await Runner.run(root, "start", run_config=config)
        state = result.to_state()
        state.approve(result.interruptions[0])
        saved = state.to_string()
        root.handoffs.reverse()
        restored = await RunState.from_string(root, saved)
        await Runner.run(root, restored, run_config=config)
        assert calls == ["east"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("nested", "disabled_locals"), [(True, False), (False, False), (False, True)]
    )
    async def test_memory_dispatch_approval_survives_parent_reordering(
        self, nested: bool, disabled_locals: bool
    ) -> None:
        calls: list[str] = []

        def gateway(label: str) -> Agent[Any]:
            @function_tool(needs_approval=nested)
            def act() -> str:
                calls.append(label)
                return label

            worker: SandboxAgent[Any] = SandboxAgent(
                name="worker",
                model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="act")]]),
                capabilities=[Memory(read=None)],
                tools=[act],
                tool_use_behavior="stop_on_first_tool",
            )

            @function_tool(name_override="delegate", is_enabled=False)
            def disabled_one() -> str:
                raise AssertionError

            @function_tool(name_override="delegate", is_enabled=False)
            def disabled_two() -> str:
                raise AssertionError

            aliases = [disabled_one, disabled_two] if disabled_locals else []
            return Agent(
                name="gateway",
                model=ScriptedModel(
                    [[get_function_tool_call("delegate", '{"input":"work"}', call_id="delegate")]]
                ),
                tools=[worker.as_tool("delegate", "Work", needs_approval=not nested), *aliases],
                tool_use_behavior="stop_on_first_tool",
            )

        first, second = gateway("A"), gateway("B")
        root: Agent[Any] = Agent(
            name="root",
            model=ScriptedModel([[get_handoff_tool_call(second, "to_b", call_id="goB")]]),
            handoffs=[
                handoff(first, tool_name_override="to_a"),
                handoff(second, tool_name_override="to_b"),
            ],
        )
        config = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        # The nested context serializes integer keys as strings, changing sort order.
        paused = await Runner.run(
            root, "go", context={"per_account": {2: "two", 10: "ten"}}, run_config=config
        )
        state = paused.to_state()
        state.approve(paused.interruptions[0])
        saved = state.to_string()
        root.handoffs.reverse()
        restored = await RunState.from_string(root, saved)
        original = second.tools
        second.tools = first.tools
        with pytest.raises(UserError, match="original SDK"):
            restored.to_string()
        with pytest.raises(UserError, match="original SDK|different agent tool target"):
            await Runner.run(root, restored, run_config=config)
        assert not calls
        second.tools = original
        restored = await RunState.from_string(root, saved)
        result = await Runner.run(root, restored, run_config=config)
        assert not result.interruptions
        assert calls == ["B"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("nested", [True, False])
    async def test_memory_delegate_cannot_switch_enabled_worker(self, nested: bool) -> None:
        calls: list[str] = []
        enabled = "A"

        def worker(label: str) -> SandboxAgent[Any]:
            @function_tool(needs_approval=nested)
            def act() -> str:
                calls.append(label)
                return label

            return SandboxAgent(
                name="worker",
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="act")]]),
                tools=[act],
                tool_use_behavior="stop_on_first_tool",
            )

        a, b = worker("A"), worker("B")
        root: Agent[Any] = Agent(
            name="root",
            tools=[
                a.as_tool(
                    "delegate",
                    "A",
                    needs_approval=not nested,
                    is_enabled=lambda _ctx, _agent: enabled == "A",
                ),
                b.as_tool(
                    "delegate",
                    "B",
                    needs_approval=not nested,
                    is_enabled=lambda _ctx, _agent: enabled == "B",
                ),
                b.as_tool("extra", "B extra", is_enabled=False),
            ],
            model=ScriptedModel(
                [[get_function_tool_call("delegate", '{"input":"work"}', call_id="call")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        config = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        paused = await Runner.run(root, "go", run_config=config)
        state = paused.to_state()
        state.approve(paused.interruptions[0])
        saved = state.to_string()
        enabled = "B"
        with pytest.raises(UserError, match="original SDK"):
            await RunState.from_string(root, saved)
        enabled = "A"
        restored = await RunState.from_string(root, saved)
        enabled = "B"
        with pytest.raises(UserError, match="different agent tool target"):
            await Runner.run(root, restored, run_config=config)
        assert not calls
        enabled = "A"
        root.tools.reverse()
        restored = await RunState.from_string(root, saved)
        await Runner.run(root, restored, run_config=config)
        assert calls == ["A"]

    @pytest.mark.asyncio
    async def test_standing_grant_requires_original_delegate_invoker(self) -> None:
        @function_tool(needs_approval=True)
        def pause() -> str:
            return "done"

        workers = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_text_message("ok")], [get_text_message("again")]]),
            )
            for _ in range(2)
        ]

        def delegate(worker: Agent[Any]) -> FunctionTool:
            return worker.as_tool(
                "work",
                "work",
                needs_approval=True,
                run_config=RunConfig(
                    tracing_disabled=True,
                    sandbox=SandboxRunConfig(session=scripted_sandbox_session()),
                ),
            )

        original = delegate(workers[0])
        gates = [
            Agent[Any](
                name="gateway",
                hooks=AgentHooks(),
                tools=[tool, pause],
                model=ScriptedModel(
                    [
                        [get_function_tool_call("work", '{"input":"go"}', call_id="d")],
                        [get_function_tool_call("pause", "{}", call_id="p")],
                        [get_function_tool_call("work", '{"input":"go"}', call_id="next")],
                        [get_text_message("done")],
                    ]
                ),
            )
            for tool in (original, delegate(workers[1]))
        ]
        root = Agent[Any](
            name="root",
            handoffs=[
                handoff(gates[0], tool_name_override="east"),
                handoff(gates[1], tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(gates[0], "east", call_id="h")]]),
        )
        cfg = RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=True)
        state = (await Runner.run(root, state, run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        original.on_invoke_tool = delegate(workers[0]).on_invoke_tool
        restored = await RunState.from_string(root, saved)
        result = await Runner.run(root, restored, run_config=cfg)
        assert [item.tool_name for item in result.interruptions] == ["work"]
        assert isinstance(workers[0].model, ScriptedModel) and len(workers[0].model.calls) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancel", [False, True])
    @pytest.mark.parametrize("nested", [False, True])
    @pytest.mark.parametrize("edit_config", [False, True])
    async def test_parent_lookup_keeps_the_original_delegate_session(
        self, cancel: bool, nested: bool, edit_config: bool
    ) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=nested)
        def check() -> str:
            calls.append("check")
            return "ok"

        worker = SandboxAgent[Any](
            name="worker",
            capabilities=[Memory(read=None)],
            tools=[check],
            model=ScriptedModel([[get_function_tool_call("check", "{}", call_id="check")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        sandbox = SandboxRunConfig(session=scripted_sandbox_session())
        other = scripted_sandbox_session()

        def delegate(config: SandboxRunConfig) -> FunctionTool:
            return worker.as_tool(
                "delegate",
                "work",
                needs_approval=not nested,
                run_config=RunConfig(tracing_disabled=True, sandbox=config),
                failure_error_function=None,
            )

        gate = Agent[Any](
            name="gate",
            hooks=AgentHooks(),
            tools=[delegate(sandbox)],
            model=ScriptedModel(
                [[get_function_tool_call("delegate", '{"input":"go"}', call_id="d")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        peer = gate.clone(tools=[worker.clone().as_tool("delegate", "work")])
        loading = False

        def enabled(_: RunContextWrapper[Any], owner: Agent[Any]) -> bool:
            if loading:
                if edit_config:
                    sandbox.session = other
                else:
                    gate.tools = [delegate(SandboxRunConfig(session=other))]
                if cancel:
                    raise asyncio.CancelledError
            return True

        root = Agent[Any](
            name="root",
            tools=[
                gate.as_tool("east", "work", is_enabled=enabled, failure_error_function=None),
                peer.as_tool("west", "work"),
            ],
            model=ScriptedModel(
                [[get_function_tool_call("east", '{"input":"go"}', call_id="route")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        cfg = RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        loading = True
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await RunState.from_string(root, saved)
            loading = False
        with pytest.raises(UserError, match="Cannot safely restore sandbox memory workers"):
            await RunState.from_string(root, saved)
        assert not calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize("replace", [False, True])
    @pytest.mark.parametrize("nested", [False, True])
    async def test_injected_session_ignores_unused_client(
        self, replace: bool, nested: bool
    ) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=nested)
        def check() -> str:
            calls.append("check")
            return "ok"

        worker = SandboxAgent[Any](
            name="worker",
            capabilities=[Memory(read=None)],
            tools=[check],
            model=ScriptedModel([[get_function_tool_call("check", "{}", call_id="c")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        root = Agent[Any](
            name="root",
            tools=[
                worker.as_tool(
                    "east", "work", needs_approval=not nested, failure_error_function=None
                ),
                worker.clone().as_tool("west", "work"),
            ],
            model=ScriptedModel([[get_function_tool_call("east", '{"input":"go"}', call_id="d")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        session = scripted_sandbox_session()
        first = RunConfig(
            tracing_disabled=True,
            sandbox=SandboxRunConfig(client=_ManifestSessionClient(), session=session),
        )
        state = (await Runner.run(root, "go", run_config=first)).to_state()
        state.approve(state.get_interruptions()[0])
        live = SandboxRunConfig(
            session=session, client=_ManifestSessionClient() if replace else None
        )
        result = await Runner.run(
            root, state, run_config=RunConfig(tracing_disabled=True, sandbox=live)
        )
        assert result.final_output == "ok"
        assert calls == ["check"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("save", [True, False])
    @pytest.mark.parametrize(
        "mode",
        [
            "state",
            "snapshot",
            "guardrail",
            "default_root",
            "configured_root",
            "state_root",
            "typed",
        ],
    )
    async def test_delegate_workspace_during_child_setup(self, mode: str, save: bool) -> None:
        from collections import OrderedDict
        from types import MappingProxyType

        from pydantic import ConfigDict, Field, PrivateAttr

        from agents.sandbox.session import BaseSandboxClientOptions

        @dataclass
        class Handle:
            __slots__ = ()

            def __call__(self) -> str:
                return "east"

            def __deepcopy__(self, memo: dict[int, Any]) -> "Handle":
                raise TypeError("cannot copy a live handle")

        handle = Handle()

        class Options(BaseSandboxClientOptions):
            model_config = ConfigDict(extra="allow")
            type: str = "memory-workspace-selection"
            name: str = Field(alias="workspace")
            resource: object
            _lock: object = PrivateAttr(default_factory=threading.Lock)
            env: dict[str, str]
            view: object
            routes: OrderedDict[str, str]
            labels: set[str]

        data = {"name": "east"}
        extra: dict[str, Any] = {"name": "west"}
        typed = Options(
            routes=OrderedDict(name="east"),
            labels={"east"},
            resource=handle,
            workspace="east",
            **extra,
            env={"A": "1", "B": "2"},
            view=MappingProxyType(data),
        )
        used: list[str] = []
        roots: list[str] = []
        manifest = Manifest(root="/east")
        seed = _FakeSession(manifest).state
        seed.snapshot = NoopSnapshot(id="east")

        class Selection(RemoteSnapshotSpec):
            routes: dict[str, str]

        route = {"name": "east"}
        selected = {"name": "east", "nested": [(route,)]}
        spec = Selection(client_dependency_key="east", routes={"name": "east"})

        class Client(_ManifestSessionClient):
            async def resume(self, state: SandboxSessionState) -> SandboxSession:
                used.append(state.snapshot.id)
                roots.append(state.manifest.root)
                return await super().resume(state)

            async def create(
                self,
                *,
                snapshot: object | None = None,
                manifest: Manifest | None = None,
                options: object | None = None,
            ) -> SandboxSession:
                if mode == "typed":
                    assert isinstance(options, Options)
                    assert options.routes == {"name": "east"}
                    assert options.labels == {"east"}
                    assert options.resource is handle
                    assert options.name == "east"
                    assert options.model_extra == {"name": "west"}
                    assert isinstance(options.view, MappingProxyType)
                    assert options.view["name"] == "east"
                else:
                    assert options == {"name": "east", "nested": [({"name": "east"},)]}
                assert isinstance(snapshot, Selection)
                assert snapshot.routes == {"name": "east"}
                used.append(snapshot.client_dependency_key)
                assert manifest is not None
                roots.append(manifest.root)
                return await super().create(snapshot=snapshot, manifest=manifest)

            async def delete(self, session: SandboxSession) -> SandboxSession:
                roots.append(session.state.manifest.root)
                return await super().delete(session)

        class History(SimpleListSession):
            async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
                await asyncio.sleep(0)
                selected["name"] = "west"
                route["name"] = "west"
                typed.routes["name"] = "west"
                data["name"] = "west"
                typed.labels.clear()
                typed.labels.add("west")
                spec.routes["name"] = "west"
                if mode == "state":
                    seed.snapshot = NoopSnapshot(id="west")
                elif mode == "snapshot":
                    spec.client_dependency_key = "west"
                elif mode.endswith("_root"):
                    manifest.root = "/west"
                return []

        @input_guardrail(run_in_parallel=False)
        async def switch(
            ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
        ) -> GuardrailFunctionOutput:
            if mode == "guardrail":
                config = cast(RunConfig, getattr(ctx, "run_config", None))
                assert config.sandbox is not None
                config.sandbox.session_state = seed.model_copy(
                    update={"snapshot": NoopSnapshot(id="west")}
                )
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

        worker = SandboxAgent[Any](
            name="worker",
            default_manifest=manifest if mode == "default_root" else None,
            input_guardrails=[switch],
            capabilities=[Memory(read=None)],
            model=ScriptedModel([[get_text_message("ok")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True,
            sandbox=SandboxRunConfig(
                client=Client(),
                options=typed if mode == "typed" else selected,
                manifest=None if mode == "default_root" else manifest,
                snapshot=spec,
                session_state=seed if mode in ("state", "state_root", "guardrail") else None,
            ),
        )
        root = Agent[Any](
            name="root",
            tools=[
                worker.as_tool(
                    "east",
                    "run",
                    needs_approval=True,
                    session=History(),
                    run_config=None if save else cfg,
                    failure_error_function=None,
                ),
                worker.clone().as_tool("west", "run"),
            ],
            model=ScriptedModel([[get_function_tool_call("east", '{"input":"go"}', call_id="d")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        parent = cfg if save else RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "go", run_config=parent)).to_state()
        state.approve(state.get_interruptions()[0])
        if save:
            state = await RunState.from_string(root, state.to_string())
        if mode == "typed":
            # Rebuilding equivalent options must preserve a live grant.
            typed = Options(
                routes=OrderedDict(name="east"),
                labels={"east"},
                resource=handle,
                workspace="east",
                **extra,
                env={"B": "2", "A": "1"},
                view=MappingProxyType(data),
            )
            assert cfg.sandbox is not None
            cfg.sandbox = replace(cfg.sandbox, options=typed)
        result = await Runner.run(root, state, run_config=parent)
        assert result.final_output == "ok"
        assert used == ["east"]
        assert roots == ["/east", "/east"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("restored", [True, False])
    @pytest.mark.parametrize(
        ("direct", "retry"),
        [(True, None), (True, "gateway"), (True, "session"), (True, "cwd"), (False, None)],
    )
    async def test_resumed_worker_keeps_shell_workspace(
        self, direct: bool, restored: bool, retry: str | None
    ) -> None:
        from agents.sandbox.capabilities import Shell
        from agents.sandbox.types import ExecResult

        sessions = [
            scripted_sandbox_session(
                [
                    {"method": "exec", "result": ExecResult(stdout=b"ok", stderr=b"", exit_code=0)}
                    for _ in range(5)
                ]
            )
            for _ in range(2)
        ]
        sandbox = SandboxRunConfig(
            session=sessions[1] if direct else sessions[0], cwd=None if direct else "east"
        )
        cfg = RunConfig(tracing_disabled=True, sandbox=sandbox)
        resumed = False
        fail = retry in ("session", "cwd")

        class Update(Capability):
            type: str = "update"

            def process_manifest(self, manifest: Manifest) -> Manifest:
                if resumed and direct:
                    if retry == "cwd":
                        sandbox.cwd = "west"
                    else:
                        sandbox.session = sessions[1]
                    if fail:
                        raise RuntimeError("preparation failed")
                return manifest

        def build(_: Any) -> str:
            if resumed:
                sandbox.cwd = "west"
            return "go"

        def approve(tools: Any) -> None:
            tools.exec_command.needs_approval = True

        worker = SandboxAgent[Any](
            name="worker",
            hooks=AgentHooks(),
            capabilities=[Memory(read=None), Update(), Shell(configure_tools=approve)],
            model=ScriptedModel(
                [[get_function_tool_call("exec_command", '{"cmd":"pwd"}', call_id="c")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )

        async def select(_: RunContextWrapper[Any]) -> None:
            sandbox.session = sessions[0]

        @function_tool(needs_approval=True)
        def unlock() -> str:
            return "ready"

        if direct:
            # An ordinary pause before the handoff must not pin its gateway session.
            root = Agent[Any](
                tools=[unlock],
                name="root",
                handoffs=[
                    handoff(worker, tool_name_override="east", on_handoff=select),
                    handoff(worker.clone(), tool_name_override="west"),
                ],
                model=ScriptedModel(
                    [
                        *(
                            []
                            if retry == "gateway"
                            else [[get_function_tool_call("unlock", "{}", call_id="unlock")]]
                        ),
                        [get_handoff_tool_call(worker, "east", call_id="h")],
                    ]
                ),
            )
            if retry == "gateway":
                root = Agent[Any](
                    name="caller",
                    tools=[root.as_tool("enter", "work", failure_error_function=None)],
                    model=ScriptedModel(
                        [[get_function_tool_call("enter", '{"input":"go"}', call_id="g")]]
                    ),
                    tool_use_behavior="stop_on_first_tool",
                )
        else:
            root = Agent[Any](
                name="root",
                tools=[
                    worker.as_tool(
                        "east", "work", failure_error_function=None, input_builder=build
                    ),
                    worker.clone().as_tool("west", "work"),
                ],
                model=ScriptedModel(
                    [[get_function_tool_call("east", '{"input":"go"}', call_id="e")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        if restored:
            state = await RunState.from_string(root, state.to_string())
        if direct and retry != "gateway":
            state = (await Runner.run(root, state, run_config=cfg)).to_state()
            state.approve(state.get_interruptions()[0])
            if restored:
                state = await RunState.from_string(root, state.to_string())
        resumed = True
        if direct:
            if fail:
                with pytest.raises(RuntimeError, match="preparation failed"):
                    await Runner.run(root, state, run_config=cfg)
                fail = False
                with pytest.raises(UserError, match="different workspace"):
                    await Runner.run(root, state, run_config=cfg)
                with pytest.raises(UserError, match="different workspace"):
                    state.to_string()
                sandbox.session = sessions[0]
                sandbox.cwd = None
            await Runner.run(root, state, run_config=cfg)
            assert [c.args for c in sessions[0].calls if c.method == "exec"] == [("pwd",)]
        else:
            with pytest.raises(UserError, match="different agent tool registration"):
                await Runner.run(root, state, run_config=cfg)
            assert all("pwd" not in str(c.args) for c in sessions[0].calls)
        assert not sessions[1].calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize("relay", [False, True])
    @pytest.mark.parametrize("sandbox_gateway", [True, False])
    @pytest.mark.parametrize("switch", [None, "discovery", "dispatch"])
    async def test_handoff_inside_approved_delegate(
        self, sandbox_gateway: bool, switch: str | None, relay: bool
    ) -> None:
        session = scripted_sandbox_session()
        config = SandboxRunConfig(client=_ManifestSessionClient(), manifest=Manifest())
        loading = False
        effects: list[str] = []

        async def select(ctx: RunContextWrapper[Any]) -> None:
            if relay:
                from agents.tool_context import ToolContext

                assert isinstance(ctx, ToolContext) and ctx.run_config is not None
                assert ctx.run_config.sandbox is not None
                assert ctx.run_config.sandbox is config
                ctx.run_config.sandbox.session = session
            else:
                config.session = session

        def enabled(_: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
            if loading and switch == "discovery":
                config.session = scripted_sandbox_session()
            return True

        @function_tool(needs_approval=True)
        def act() -> str:
            effects.append("ok")
            return "ok"

        worker = SandboxAgent[Any](
            name="worker",
            capabilities=[Memory(read=None)],
            tools=[act],
            model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="a")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        entry: Agent[Any] = SandboxAgent(name="worker", capabilities=[Memory(read=None)])
        entry.handoffs = [handoff(worker, tool_name_override="select", on_handoff=select)]
        entry.model = ScriptedModel([[get_handoff_tool_call(worker, "select", call_id="s")]])
        if not sandbox_gateway:
            entry = Agent[Any](
                name="gate",
                handoffs=[handoff(entry, tool_name_override="visit")],
                model=ScriptedModel([[get_handoff_tool_call(entry, "visit", call_id="v")]]),
            )
        if relay:
            entry = Agent[Any](
                name="relay",
                tools=[entry.as_tool("visit_gate", "go", failure_error_function=None)],
                model=ScriptedModel(
                    [[get_function_tool_call("visit_gate", '{"input":"x"}', call_id="v1")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
        root = Agent[Any](
            name="caller",
            tools=[
                entry.as_tool(
                    "enter",
                    "go",
                    run_config=RunConfig(tracing_disabled=True, sandbox=config),
                    is_enabled=enabled,
                    failure_error_function=None,
                )
            ],
            model=ScriptedModel([[get_function_tool_call("enter", '{"input":"x"}', call_id="e")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        parent = RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "go", run_config=parent)).to_state()
        state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        loading = True

        async def resume() -> None:
            loaded = await RunState.from_string(root, saved)
            if switch == "dispatch":
                config.session = scripted_sandbox_session()
            await Runner.run(root, loaded, run_config=parent)

        if switch is None:
            await resume()
            assert effects == ["ok"]
        else:
            with pytest.raises(UserError, match="original SDK|registration|different workspace"):
                await resume()
            assert not effects

    @pytest.mark.asyncio
    async def test_delegate_workspace_independent_provider_handles(self) -> None:
        import gc
        import weakref

        from agents.sandbox.session import BaseSandboxClientOptions

        class Resource:
            pass

        class Handle:
            __slots__ = ("resource",)

            def __init__(self) -> None:
                self.resource = Resource()

            def __call__(self) -> Resource:
                return self.resource

        class Options(BaseSandboxClientOptions):
            type: str = "opaque-handle"
            handle: object

        def config(handle: Handle) -> RunConfig:
            return RunConfig(
                tracing_disabled=True,
                sandbox=SandboxRunConfig(
                    client=_ManifestSessionClient(),
                    manifest=Manifest(),
                    options=Options(handle=handle),
                ),
            )

        worker = SandboxAgent[Any](
            name="worker",
            capabilities=[Memory(read=None)],
            model=ScriptedModel([[get_text_message("ok")]]),
        )
        root = Agent[Any](
            name="caller",
            tools=[
                worker.as_tool("enter", "go", needs_approval=True, failure_error_function=None),
                worker.clone().as_tool("west", "west"),
            ],
            model=ScriptedModel(
                [[get_function_tool_call("enter", '{"input":"go"}', call_id=i)] for i in ("a", "b")]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        east = config(Handle())
        state = (await Runner.run(root, "go", run_config=east)).to_state()
        assert east.sandbox is not None
        east.sandbox = replace(east.sandbox)
        state.approve(state.get_interruptions()[0])
        other = Handle()
        resource = weakref.ref(other.resource)
        other_config = config(other)
        await Runner.run(root, "other", run_config=other_config)
        other_config.sandbox = SandboxRunConfig(session=scripted_sandbox_session())
        await Runner.run(
            Agent(name="ordinary", model=ScriptedModel([[get_text_message("ok")]])),
            "again",
            run_config=other_config,
        )
        del other
        gc.collect()
        assert resource() is None
        loaded = await RunState.from_string(root, state.to_string())
        assert (await Runner.run(root, loaded, run_config=east)).final_output == "ok"

        # Two independently approved runs sharing the very same handle
        # can later use one another's equivalent sandbox wrappers.
        shared = Handle()
        first = config(shared)
        assert first.sandbox is not None
        second = replace(first.sandbox, options=Options(handle=shared))
        root.model = ScriptedModel(
            [[get_function_tool_call("enter", '{"input":"go"}', call_id=i)] for i in ("c", "d")]
        )
        worker.model = ScriptedModel([[get_text_message("ok")], [get_text_message("ok")]])
        one = (await Runner.run(root, "one", run_config=first)).to_state()
        two = (
            await Runner.run(
                root, "two", run_config=RunConfig(sandbox=second, tracing_disabled=True)
            )
        ).to_state()
        for pending in (one, two):
            pending.approve(pending.get_interruptions()[0])
        first.sandbox = second
        assert (await Runner.run(root, one, run_config=first)).final_output == "ok"
        resumed = await RunState.from_string(root, two.to_string())
        assert (await Runner.run(root, resumed, run_config=first)).final_output == "ok"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stream", [True, False])
    async def test_new_workspace_with_reused_context(self, stream: bool) -> None:
        from agents.sandbox.capabilities import Shell

        def guard(tools: Any) -> None:
            tools.exec_command.needs_approval = True

        worker = SandboxAgent[Any](
            name="worker",
            capabilities=[Memory(read=None), Shell(configure_tools=guard)],
            model=ScriptedModel(
                [[get_function_tool_call("exec_command", '{"cmd":"pwd"}', call_id="cmd")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        root = Agent[Any](
            name="root",
            handoffs=[
                handoff(worker, tool_name_override="east"),
                handoff(worker.clone(), tool_name_override="west"),
            ],
            model=ScriptedModel(
                [[get_text_message("done")], [get_handoff_tool_call(worker, "east", call_id="h")]]
            ),
        )
        old = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        previous = await Runner.run(root, "first", run_config=old)
        sandbox = SandboxRunConfig(session=scripted_sandbox_session())
        current = RunConfig(tracing_disabled=True, sandbox=sandbox)
        if stream:
            result = Runner.run_streamed(
                root, "next", context=previous.context_wrapper, run_config=current
            )
            async for _ in result.stream_events():
                pass
            state = result.to_state()
        else:
            state = (
                await Runner.run(root, "next", context=previous.context_wrapper, run_config=current)
            ).to_state()
        state.approve(state.get_interruptions()[0])
        assert state.to_string()
        sandbox.session = scripted_sandbox_session()
        with pytest.raises(UserError, match="different workspace"):
            state.to_string()

    @pytest.mark.asyncio
    async def test_ordinary_delegate_workspace_can_reopen_with_new_client(self) -> None:
        @function_tool(needs_approval=True)
        def act() -> str:
            return "done"

        worker = SandboxAgent[Any](
            name="worker",
            default_manifest=Manifest(),
            tools=[act],
            model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="a")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        root = Agent[Any](
            name="root",
            tools=[worker.as_tool("enter", "go", failure_error_function=None)],
            model=ScriptedModel([[get_function_tool_call("enter", '{"input":"go"}', call_id="e")]]),
            tool_use_behavior="stop_on_first_tool",
        )

        def config() -> RunConfig:
            return RunConfig(
                tracing_disabled=True, sandbox=SandboxRunConfig(client=_ManifestSessionClient())
            )

        state = (await Runner.run(root, "go", run_config=config())).to_state()
        state.approve(state.get_interruptions()[0])
        assert (await Runner.run(root, state, run_config=config())).final_output == "done"

    @pytest.mark.asyncio
    async def test_injected_handoff_retains_client_workspace(self) -> None:
        client = _ManifestSessionClient()
        sandbox = SandboxRunConfig(client=client, manifest=Manifest())
        config = RunConfig(tracing_disabled=True, sandbox=sandbox)

        async def inject(_: RunContextWrapper[Any]) -> None:
            sandbox.session = scripted_sandbox_session()

        async def release(_: RunContextWrapper[Any]) -> None:
            sandbox.session = None

        @function_tool(needs_approval=True)
        def unlock() -> str:
            return "ok"

        first = SandboxAgent[Any](name="worker", capabilities=[Memory(read=None)])
        second = first.clone()
        gate = Agent[Any](
            name="gate", tools=[unlock], handoffs=[handoff(first, tool_name_override="back")]
        )
        first.handoffs = [handoff(second, tool_name_override="visit", on_handoff=inject)]
        second.handoffs = [handoff(gate, tool_name_override="pause", on_handoff=release)]
        first.model = ScriptedModel(
            [[get_handoff_tool_call(second, "visit", call_id="v")], [get_text_message("done")]]
        )
        second.model = ScriptedModel([[get_handoff_tool_call(gate, "pause", call_id="p")]])
        gate.model = ScriptedModel(
            [
                [get_function_tool_call("unlock", "{}", call_id="u")],
                [get_handoff_tool_call(first, "back", call_id="b")],
            ]
        )
        state = (await Runner.run(first, "go", run_config=config)).to_state()
        state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        assert len(json.loads(saved)["sandbox"]["sessions_by_agent"]) == 1
        restored = await RunState.from_string(first, saved)
        assert (await Runner.run(first, restored, run_config=config)).final_output == "done"
        assert len(client.created_manifests) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sticky", [True, False])
    async def test_resave_inherited_delegate_workspace(self, sticky: bool) -> None:
        east = _ManifestSessionClient()
        west = _ManifestSessionClient()
        sandbox = SandboxRunConfig(client=east, manifest=Manifest())
        config = RunConfig(tracing_disabled=True, sandbox=sandbox)
        resumed = False

        def enabled(ctx: RunContextWrapper[Any], owner: Agent[Any]) -> bool:
            if resumed and not sticky:
                sandbox.client = west
                raise ValueError("lookup failed")
            return True

        def build(_: Any) -> str:
            sandbox.client = west
            raise ValueError("input failed")

        @function_tool(needs_approval=True)
        def pause() -> str:
            return "ok"

        worker = SandboxAgent[Any](name="worker", capabilities=[Memory(read=None)])
        root = Agent[Any](
            name="root",
            tools=[
                worker.as_tool(
                    "east",
                    "run",
                    needs_approval=True,
                    input_builder=build,
                    is_enabled=enabled,
                    failure_error_function=lambda ctx, exc: "retry",
                ),
                worker.clone().as_tool("west", "run"),
                pause,
            ],
            model=ScriptedModel(
                [
                    [get_function_tool_call("east", '{"input":"go"}', call_id="a")],
                    [get_function_tool_call("pause", "{}", call_id="p")],
                    [get_function_tool_call("east", '{"input":"go"}', call_id="b")],
                    [get_text_message("done")],
                ]
            ),
        )
        state = (await Runner.run(root, "go", run_config=config)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=sticky)
        state = await RunState.from_string(root, state.to_string())
        resumed = True
        if not sticky:
            with pytest.raises(ValueError, match="lookup failed"):
                await Runner.run(root, state, run_config=config)
            with pytest.raises(UserError, match="different agent tool registration"):
                state.to_string()
            return
        state = (await Runner.run(root, state, run_config=config)).to_state()
        state.approve(state.get_interruptions()[0])
        restored = await RunState.from_string(root, state.to_string())
        result = await Runner.run(root, restored, run_config=config)
        assert [item.tool_name for item in result.interruptions] == ["east"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["state", "configured", "default"])
    async def test_approved_worker_checks_mount_before_deepcopy(self, source: str) -> None:
        class Pattern(RcloneMountPattern):
            def __deepcopy__(self, memo: dict[int, Any] | None = None) -> "Pattern":
                raise AssertionError("unvalidated pattern was copied")

        class Client(_ManifestSessionClient):
            async def resume(self, state: SandboxSessionState) -> SandboxSession:
                raise AssertionError("unvalidated session was resumed")

        client = Client()
        manifest = Manifest(
            entries={
                "data": S3Mount(
                    bucket="test", mount_strategy=InContainerMountStrategy(pattern=Pattern())
                )
            }
        )
        config = RunConfig(
            tracing_disabled=True,
            sandbox=SandboxRunConfig(
                client=client,
                manifest=manifest if source == "configured" else None,
                session_state=_FakeSession(manifest).state if source == "state" else None,
            ),
        )
        worker = SandboxAgent[Any](
            name="worker",
            capabilities=[Memory(read=None)],
            default_manifest=manifest if source == "default" else None,
            model=ScriptedModel([[get_text_message("ok")]]),
        )
        root = Agent[Any](
            name="root",
            tools=[
                worker.as_tool(
                    "east",
                    "run",
                    needs_approval=True,
                    run_config=config,
                    failure_error_function=None,
                ),
                worker.clone().as_tool("west", "run"),
            ],
            model=ScriptedModel([[get_function_tool_call("east", '{"input":"go"}', call_id="d")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        parent = RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "go", run_config=parent)).to_state()
        state.approve(state.get_interruptions()[0])
        state = await RunState.from_string(root, state.to_string())
        with pytest.raises(UserError, match="custom mount patterns"):
            await Runner.run(root, state, run_config=parent)
        assert client.created_manifests == []

    @pytest.mark.asyncio
    async def test_live_snapshot_factory_on_ordinary_tool(self) -> None:
        class Factory(SnapshotSpec):
            type: str = "factory"
            produce: Callable[[str], SnapshotBase]

            def build(self, snapshot_id: str) -> SnapshotBase:
                return self.produce(snapshot_id)

        cfg = RunConfig(
            tracing_disabled=True,
            sandbox=SandboxRunConfig(
                client=_ManifestSessionClient(),
                manifest=Manifest(),
                snapshot=Factory(produce=lambda key: NoopSnapshot(id=key)),
            ),
        )
        child = SandboxAgent[Any](
            name="child", capabilities=[], model=ScriptedModel([[get_text_message("ok")]])
        )
        root = Agent[Any](
            name="root",
            tools=[child.as_tool("work", "run", failure_error_function=None)],
            model=ScriptedModel([[get_function_tool_call("work", '{"input":"go"}', call_id="c")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        assert (await Runner.run(root, "go", run_config=cfg)).final_output == "ok"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("config_source", ["parent", "tool", "restored_tool"])
    @pytest.mark.parametrize(
        "change",
        [
            "omit",
            "copy",
            "client",
            "same_seed",
            "before_start",
            "snapshot",
            "edit",
            "options",
            "path",
            "inactive",
        ],
    )
    async def test_saved_child_uses_its_workspace(self, config_source: str, change: str) -> None:
        inherited = config_source == "parent"
        calls: list[str] = []
        fresh = change in {
            "same_seed",
            "before_start",
            "snapshot",
            "edit",
            "options",
            "path",
            "inactive",
        }

        @function_tool(needs_approval=not fresh)
        def check() -> str:
            calls.append("check")
            return "ok"

        worker = SandboxAgent[Any](
            name="worker",
            capabilities=[Memory(read=None)],
            tools=[check],
            model=ScriptedModel([[get_function_tool_call("check", "{}", call_id="c")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        seed = _FakeSession(Manifest()).state
        client = _ManifestSessionClient()
        config = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(client=client, session_state=seed)
        )
        sandbox = config.sandbox
        assert sandbox is not None
        if change in ("snapshot", "options", "path"):
            sandbox.options = {"name": "".join(["ea", "st"])}
            sandbox.session_state = None
            sandbox.snapshot = (
                LocalSnapshotSpec(base_path=Path("/east")) if change == "path" else seed.snapshot
            )
        resuming = False

        def refresh() -> None:
            if resuming and change == "copy" and config.sandbox is not None:
                config.sandbox.session_state = seed.model_copy(deep=True)

        def enable(_: RunContextWrapper[Any], owner: Agent[Any]) -> bool:
            if resuming and change in ("snapshot", "inactive"):
                sandbox.snapshot = _FakeSession(Manifest()).state.snapshot
            if resuming and change == "options":
                assert isinstance(sandbox.options, dict)
                sandbox.options.clear()
                sandbox.options["name"] = "".join(["we", "st"])
            if resuming and change == "path":
                assert isinstance(sandbox.snapshot, LocalSnapshotSpec)
                sandbox.snapshot.base_path = Path("/neutral")
                sandbox.snapshot.base_path = Path("/west")
            if resuming and change == "inactive":
                sandbox.options = {"name": "west"}
            if resuming and change == "edit":
                seed.snapshot = _FakeSession(Manifest()).state.snapshot
            refresh()
            return True

        def build(options: Any) -> str:
            refresh()
            return "go"

        root = Agent[Any](
            name="root",
            tools=[
                worker.as_tool(
                    "east",
                    "work",
                    needs_approval=fresh,
                    is_enabled=enable,
                    input_builder=build,
                    failure_error_function=None,
                    run_config=None if inherited else config,
                ),
                worker.clone().as_tool("west", "work"),
            ],
            model=ScriptedModel([[get_function_tool_call("east", '{"input":"go"}', call_id="d")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        parent = config if inherited else RunConfig(tracing_disabled=True)
        if inherited and change == "omit":
            state = (
                await Runner.run(
                    root,
                    "go",
                    run_config=RunConfig(
                        tracing_disabled=True,
                        sandbox=SandboxRunConfig(client=client, session_state=seed),
                    ),
                )
            ).to_state()
            # A temporary parent config may be gone before the first save.
            state.to_string()
        else:
            state = (await Runner.run(root, "go", run_config=parent)).to_state()
        state.approve(state.get_interruptions()[0])
        resuming = not fresh
        if config_source == "restored_tool":
            state = await RunState.from_json(root, state.to_json())
        resuming = True
        if change == "same_seed":
            config.sandbox = SandboxRunConfig(client=client, session_state=seed)
        elif change not in ("snapshot", "edit", "options", "path", "inactive"):
            config.sandbox = SandboxRunConfig(
                client=_ManifestSessionClient() if change == "client" else client,
                session_state=seed.model_copy(deep=True) if change == "copy" else None,
            )
        if (fresh and change not in ("inactive", "same_seed")) or change == "client":
            with pytest.raises(UserError, match="different agent tool registration"):
                await Runner.run(root, state, run_config=parent)
            if fresh and not inherited:
                with pytest.raises(UserError, match="different agent tool registration"):
                    state.to_string()
            assert not calls
        else:
            result = await Runner.run(root, state, run_config=parent)
            assert result.final_output == "ok"
            assert calls == ["check"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("saved", [False, True])
    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("inherited", [False, True])
    @pytest.mark.parametrize(
        "stage", ["hook", "builder", "nested_builder", "prepare", "nested_prepare"]
    )
    async def test_keep_delegate_session_through_dispatch(
        self, saved: bool, stream: bool, stage: str, inherited: bool
    ) -> None:
        nested = stage.startswith("nested_")
        calls: list[str] = []
        sandbox = SandboxRunConfig(session=scripted_sandbox_session())
        resumed = False

        @function_tool(needs_approval=nested)
        def check() -> str:
            calls.append("check")
            return "ok"

        class Switch(RunHooks[Any]):
            async def on_tool_start(
                self, context: RunContextWrapper[Any], agent: Agent[Any], tool: Tool
            ) -> None:
                if stage == "hook":
                    await asyncio.sleep(0)
                    sandbox.session = scripted_sandbox_session()

        async def build(options: Any) -> str:
            if resumed and stage.endswith("builder"):
                await asyncio.sleep(0)
                sandbox.session = scripted_sandbox_session()
            return "go"

        worker = SandboxAgent[Any](
            name="worker",
            hooks=AgentHooks(),
            capabilities=[Memory(read=None)],
            tools=[check],
            model=ScriptedModel([[get_function_tool_call("check", "{}", call_id="check")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        east = worker.as_tool(
            "east",
            "work",
            input_builder=build,
            needs_approval=not nested,
            run_config=None if inherited else RunConfig(tracing_disabled=True, sandbox=sandbox),
            failure_error_function=None,
        )
        root = Agent[Any](
            name="root",
            tools=[east, worker.clone().as_tool("west", "work")],
            model=ScriptedModel(
                [[get_function_tool_call("east", '{"input":"go"}', call_id="route")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        cfg = RunConfig(tracing_disabled=True, sandbox=sandbox if inherited else None)
        if stage.endswith("prepare"):

            class Prepare(Capability):
                type: str = "prepare"

                def tools(self) -> list[Tool]:
                    if resumed:
                        sandbox.session = scripted_sandbox_session()
                    return []

            root = SandboxAgent[Any](
                name=root.name,
                tools=root.tools,
                model=root.model,
                tool_use_behavior=root.tool_use_behavior,
                capabilities=[Prepare()],
            )
            if not inherited:
                cfg.sandbox = SandboxRunConfig(session=scripted_sandbox_session())
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        if saved:
            state = await RunState.from_string(root, state.to_string())
        resumed = True
        with pytest.raises(UserError, match="different agent tool registration"):
            if stream:
                run = Runner.run_streamed(root, state, run_config=cfg, hooks=Switch())
                async for _ in run.stream_events():
                    pass
            else:
                await Runner.run(root, state, run_config=cfg, hooks=Switch())
        assert not calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["later", "unchanged", "detached", "unanswered"])
    async def test_inherited_grant_before_discovery(self, mode: str) -> None:
        sandbox = SandboxRunConfig(session=scripted_sandbox_session())
        cfg = RunConfig(tracing_disabled=True, sandbox=sandbox)
        switch = False
        calls: list[str] = []

        def discover(_: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
            if switch:
                sandbox.session = scripted_sandbox_session()
            return True

        @function_tool
        def inspect_workspace() -> str:
            calls.append("work")
            return "ok"

        @function_tool(needs_approval=True)
        def pause() -> str:
            nonlocal switch
            switch = mode == "later"
            return "ok"

        worker = SandboxAgent[Any](
            name="worker",
            hooks=AgentHooks(),
            capabilities=[Memory(read=None)],
            tools=[inspect_workspace],
            tool_use_behavior="stop_on_first_tool",
            model=ScriptedModel(
                [[get_function_tool_call("inspect_workspace", "{}", call_id=k)] for k in ("x", "y")]
            ),
        )
        work = worker.as_tool(
            "work", "work", needs_approval=True, is_enabled=discover, failure_error_function=None
        )
        steps: list[list[Any]] = [
            [get_function_tool_call("work", '{"input":"go"}', call_id=k)] for k in ("a", "b")
        ]
        reuse = mode in ("detached", "unanswered")
        if not reuse:
            steps.insert(1, [get_function_tool_call("pause", "{}", call_id="p")])
            steps.append([get_text_message("done")])
        root = Agent[Any](
            name="root",
            tools=[work, worker.clone().as_tool("peer", "peer"), pause],
            model=ScriptedModel(steps),
        )
        initial = await Runner.run(root, "go", run_config=cfg)
        if reuse:
            if mode == "unanswered":
                loaded = await RunState.from_string(root, initial.to_state().to_string())
                initial = await Runner.run(root, loaded, run_config=cfg)
            detached = initial.to_state().get_interruptions()[0]
            initial.context_wrapper.approve_tool(detached, always_approve=True)
            switch = True
            result = await Runner.run(
                root, "again", context=initial.context_wrapper, run_config=cfg
            )
            assert not calls
        else:
            state = initial.to_state()
            state.approve(state.get_interruptions()[0], always_approve=True)
            state = (await Runner.run(root, state, run_config=cfg)).to_state()
            assert calls == ["work"]
            state.approve(state.get_interruptions()[0])
            restored = await RunState.from_string(root, state.to_string())
            result = await Runner.run(root, restored, run_config=cfg)
            if mode == "unchanged":
                assert calls == ["work", "work"]
                assert result.final_output == "done"
                return
            assert calls == ["work"]
        assert [i.tool_name for i in result.interruptions] == ["work"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("late", [False, True])
    @pytest.mark.parametrize("inherited", [False, True])
    async def test_standing_delegate_session_after_policy(
        self, late: bool, inherited: bool
    ) -> None:
        calls: list[str] = []
        sandbox = SandboxRunConfig(session=scripted_sandbox_session())
        previous: Any = None

        @function_tool
        def check() -> str:
            calls.append("check")
            return "ok"

        def enabled(_: RunContextWrapper[Any], owner: Agent[Any]) -> bool:
            if not late and calls:
                sandbox.session = scripted_sandbox_session()
            return True

        async def approve(*args: Any) -> bool:
            if previous is not None:
                await asyncio.sleep(0)
                previous.context_wrapper.approve_tool(
                    previous.interruptions[0], always_approve=True
                )
            return True

        class Switch(RunHooks[Any]):
            async def on_tool_start(
                self, context: RunContextWrapper[Any], agent: Agent[Any], tool: Tool
            ) -> None:
                sandbox.session = scripted_sandbox_session()

        worker = SandboxAgent[Any](
            name="worker",
            hooks=AgentHooks(),
            capabilities=[Memory(read=None)],
            tools=[check],
            model=ScriptedModel(
                [[get_function_tool_call("check", "{}", call_id=k)] for k in ("one", "two")]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        work = worker.as_tool(
            "work",
            "work",
            needs_approval=approve,
            is_enabled=enabled,
            failure_error_function=None,
            run_config=None if inherited else RunConfig(tracing_disabled=True, sandbox=sandbox),
        )
        root = Agent[Any](
            name="root",
            tools=[work, worker.clone().as_tool("peer", "peer")],
            model=ScriptedModel(
                [
                    [get_function_tool_call("work", '{"input":"go"}', call_id=k)]
                    for k in ("first", "second")
                ]
            ),
        )
        cfg = RunConfig(tracing_disabled=True, sandbox=sandbox if inherited else None)
        paused = await Runner.run(root, "go", run_config=cfg)
        if late:
            previous = paused
            root.tools = [work]
            with pytest.raises(UserError, match="different agent tool registration"):
                await Runner.run(
                    root, "again", context=paused.context_wrapper, run_config=cfg, hooks=Switch()
                )
            assert not calls
        else:
            state = paused.to_state()
            state.approve(state.get_interruptions()[0], always_approve=True)
            loaded = await RunState.from_string(root, state.to_string())
            result = await Runner.run(root, loaded, run_config=cfg)
            assert [item.tool_name for item in result.interruptions] == ["work"]
            assert calls == ["check"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reuse", [False, True])
    async def test_standing_delegate_session_at_later_pause(self, reuse: bool) -> None:
        calls: list[str] = []
        sandbox = SandboxRunConfig(session=scripted_sandbox_session())

        @function_tool
        def check() -> str:
            calls.append("check")
            return "ok"

        @function_tool(needs_approval=True)
        def pause() -> str:
            return "ok"

        worker = SandboxAgent[Any](
            name="worker",
            hooks=AgentHooks(),
            capabilities=[Memory(read=None)],
            tools=[check],
            model=ScriptedModel(
                [[get_function_tool_call("check", "{}", call_id=k)] for k in ("a", "b")]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        work = worker.as_tool(
            "work",
            "work",
            needs_approval=True,
            failure_error_function=None,
            run_config=RunConfig(tracing_disabled=True, sandbox=sandbox),
        )
        steps = [
            [get_function_tool_call("work", '{"input":"go"}', call_id=k)]
            for k in ("first", "second")
        ]
        if not reuse:
            steps.insert(1, [get_function_tool_call("pause", "{}", call_id="p")])
        gate = Agent[Any](
            name="gate",
            hooks=AgentHooks(),
            tools=[work, pause],
            model=ScriptedModel(steps),
            tool_use_behavior="stop_on_first_tool" if reuse else "run_llm_again",
        )
        other = worker.clone().as_tool("other", "other")
        peer = gate.clone(tools=[other, pause])
        loading = False

        def enabled(_: RunContextWrapper[Any], owner: Agent[Any]) -> bool:
            if loading:
                sandbox.session = scripted_sandbox_session()
            return True

        class Refresh(RunHooks[Any]):
            async def on_tool_start(
                self, context: RunContextWrapper[Any], agent: Agent[Any], tool: Tool
            ) -> None:
                sandbox.session = scripted_sandbox_session()

        root = Agent[Any](
            name="root",
            tools=[
                gate.as_tool("east", "work", is_enabled=enabled, failure_error_function=None),
                peer.as_tool("west", "work"),
            ],
            model=ScriptedModel(
                [[get_function_tool_call("east", '{"input":"go"}', call_id="route")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        if reuse:
            root = gate
            root.tools.append(other)
        cfg = RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=True)
        state = await RunState.from_string(root, state.to_string())
        result = await Runner.run(root, state, run_config=cfg)
        assert calls == ["check"]
        if reuse:
            root.tools = [work]
            with pytest.raises(UserError, match="different agent tool registration"):
                await Runner.run(
                    root, "again", context=result.context_wrapper, run_config=cfg, hooks=Refresh()
                )
        else:
            state = result.to_state()
            state.approve(state.get_interruptions()[0])
            saved = state.to_string()
            loading = True
            state = await RunState.from_string(root, saved)
            loading = False
            result = await Runner.run(root, state, run_config=cfg)
            assert [item.tool_name for item in result.interruptions] == ["work"]
        assert calls == ["check"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("nested", [True, False])
    async def test_unique_parent_keeps_the_approved_worker_session(self, nested: bool) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=nested)
        def check() -> str:
            calls.append("check")
            return "ok"

        workers = [
            SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks(),
                capabilities=[Memory(read=None)],
                tools=[check],
                model=ScriptedModel([[get_function_tool_call("check", "{}", call_id="check")]]),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        configs = [
            RunConfig(
                tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
            )
            for _ in workers
        ]

        def east(session: int) -> FunctionTool:
            return workers[0].as_tool(
                "east", "work", needs_approval=not nested, run_config=configs[session]
            )

        original = east(0)
        root: Agent[Any] = Agent(
            name="root",
            tools=[original, workers[1].as_tool("west", "work", run_config=configs[1])],
            model=ScriptedModel(
                [[get_function_tool_call("east", '{"input":"go"}', call_id="work")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        config = RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "start", run_config=config)).to_state()
        state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        replacement = east(1)
        callback = original.on_invoke_tool
        original.on_invoke_tool = replacement.on_invoke_tool
        with pytest.raises(UserError, match="Cannot safely restore sandbox memory workers"):
            await RunState.from_string(root, saved)
        assert not calls
        original.on_invoke_tool = callback
        for in_place in (False, True):
            restored = await RunState.from_string(root, saved)
            callback = original.on_invoke_tool
            if in_place:
                original.on_invoke_tool = replacement.on_invoke_tool
            else:
                root.tools[0] = replacement
            with pytest.raises(UserError, match="different agent tool registration"):
                restored.to_string()
            with pytest.raises(UserError, match="different agent tool registration"):
                await Runner.run(root, restored, run_config=config)
            assert calls == []
            root.tools[0] = original
            original.on_invoke_tool = callback
        if not nested:

            class Refresh(RunHooks[Any]):
                async def on_tool_start(
                    self, context: RunContextWrapper[Any], agent: Agent[Any], tool: Tool
                ) -> None:
                    await asyncio.sleep(0)
                    original.on_invoke_tool = replacement.on_invoke_tool

            for stream in (False, True):
                restored = await RunState.from_string(root, saved)
                with pytest.raises(UserError, match="changed after approval"):
                    if stream:
                        streamed = Runner.run_streamed(
                            root, restored, run_config=config, hooks=Refresh()
                        )
                        async for _ in streamed.stream_events():
                            pass
                    else:
                        await Runner.run(root, restored, run_config=config, hooks=Refresh())
                original.on_invoke_tool = callback
                assert not calls
        restored = await RunState.from_string(root, saved)
        root.tools.reverse()
        await Runner.run(root, restored, run_config=config)
        assert calls == ["check"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sticky", [False, True])
    async def test_deferred_memory_grant_drops_only_the_mirrored_decision(
        self, sticky: bool
    ) -> None:
        calls: list[str] = []
        active = "A"

        def handler(label: str) -> FunctionTool:
            @function_tool(
                name_override="check",
                needs_approval=True,
                defer_loading=True,
                is_enabled=lambda _ctx, _agent: active == label,
            )
            def check() -> str:
                calls.append(label)
                return label

            return check

        def gateway() -> Agent[Any]:
            return Agent(
                name="gateway",
                hooks=AgentHooks(),
                tools=[handler("A"), handler("B"), ToolSearchTool()],
                handoffs=[SandboxAgent(name="worker", capabilities=[Memory(read=None)])],
                model=ScriptedModel(
                    [[get_function_tool_call("check", "{}", "check", namespace="check")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )

        east, west = gateway(), gateway()
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(east, tool_name_override="east"),
                handoff(west, tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(east, "east", call_id="go")]]),
        )
        config = RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "start", run_config=config)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=sticky)
        saved = state.to_string()
        active = "B"
        restored = await RunState.from_string(root, saved)
        paused = await Runner.run(root, restored, run_config=config)
        [item] = paused.interruptions
        assert not calls
        assert paused.context_wrapper.is_tool_approved("check", "check") is not True
        assert (
            paused.context_wrapper.get_approval_status(
                "check",
                "check",
                existing_pending=item,
                tool_namespace=item.tool_namespace,
                tool_lookup_key=item.tool_lookup_key,
            )
            is None
        )
        fresh = paused.to_state()
        fresh.approve(item)
        await Runner.run(root, fresh, run_config=config)
        assert calls == ["B"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["delayed", "deferred", "reenable", "resave"])
    async def test_delayed_memory_approval_uses_the_selected_registration(self, mode: str) -> None:
        deferred = mode != "delayed"
        calls: list[str] = []
        active = "A"
        entered, release = asyncio.Event(), asyncio.Event()

        async def formatter(_args: Any) -> str:
            entered.set()
            await release.wait()
            return "Rejected"

        def handler(label: str, *, hidden: bool = False) -> FunctionTool:
            @function_tool(
                name_override="check",
                needs_approval=True,
                defer_loading=deferred and not hidden,
                is_enabled=lambda _ctx, _agent: not hidden and active == label,
            )
            def check() -> str:
                calls.append(label)
                return label

            return check

        @function_tool(needs_approval=True)
        def sibling() -> str:
            raise AssertionError

        def gateway() -> Agent[Any]:
            peers: list[Tool] = (
                [handler("A", hidden=True), handler("B", hidden=True), ToolSearchTool()]
                if deferred
                else [handler("B")]
            )
            return Agent(
                name="gateway",
                hooks=AgentHooks(),
                tools=[sibling, handler("A"), *peers],
                handoffs=[SandboxAgent(name="worker", capabilities=[Memory(read=None)])],
                model=ScriptedModel(
                    [
                        [
                            get_function_tool_call("sibling", "{}", call_id="s"),
                            get_function_tool_call(
                                "check", "{}", call_id="c", namespace="check" if deferred else None
                            ),
                        ]
                    ]
                ),
                tool_use_behavior="stop_on_first_tool",
            )

        east, west = gateway(), gateway()
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(east, tool_name_override="east"),
                handoff(west, tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(east, "east", call_id="go")]]),
        )
        config = RunConfig(tracing_disabled=True, tool_error_formatter=formatter)
        state = (await Runner.run(root, "start", run_config=config)).to_state()
        first, second = state.get_interruptions()
        state.reject(first)
        if deferred:
            # An inspection mirror under the bare name must not revoke the
            # grant for the distinct deferred handler.
            state.approve(second)
            release.set()
            saved = state.to_string()
            if mode in ("reenable", "resave"):
                active = "none"
            restored = await RunState.from_string(root, saved)
            active = "A"
            if mode == "resave":
                restored = await RunState.from_string(root, restored.to_string())
            await Runner.run(root, restored, run_config=config)
            assert calls == ["A"]
            return
        restored = await RunState.from_string(root, state.to_string())
        active = "B"
        pending = asyncio.create_task(Runner.run(root, restored, run_config=config))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            restored.approve(restored.get_interruptions()[1])
        finally:
            release.set()
        with pytest.raises(UserError, match="different local"):
            await pending
        assert not calls

    @pytest.mark.asyncio
    async def test_memory_approval_distinguishes_ordinary_recipients_and_rejects_duplicate_wrappers(
        self,
    ) -> None:
        calls: list[str] = []
        enabled = "A"

        def worker(label: str) -> Agent[Any]:
            @function_tool
            def act() -> str:
                calls.append(label)
                return label

            return Agent(
                name="worker",
                tools=[act],
                model=ScriptedModel([[get_function_tool_call("act", "{}", call_id=label)]]),
                tool_use_behavior="stop_on_first_tool",
            )

        a, b = worker("A"), worker("B")

        def gateway(pin: bool) -> SandboxAgent[Any]:
            config = (
                MemoryGenerateConfig(phase_one_model="gpt-5.4-mini", phase_two_model="gpt-5.5")
                if pin
                else MemoryGenerateConfig()
            )
            return SandboxAgent(
                name="gateway",
                default_manifest=Manifest(),
                capabilities=[Memory(read=None, generate=config)],
                tools=[
                    a.as_tool(
                        "delegate",
                        "A",
                        needs_approval=True,
                        is_enabled=lambda _ctx, _agent: enabled == "A",
                    ),
                    b.as_tool(
                        "delegate",
                        "B",
                        needs_approval=True,
                        is_enabled=lambda _ctx, _agent: enabled == "B",
                    ),
                    b.as_tool("extra", "Extra", is_enabled=False),
                ],
                model=ScriptedModel(
                    [[get_function_tool_call("delegate", '{"input":"test"}', call_id="act")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )

        west, east = gateway(False), gateway(True)
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(west, tool_name_override="west"),
                handoff(east, tool_name_override="east"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(west, "west", call_id="go")]]),
        )
        config = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(client=_ManifestSessionClient())
        )
        paused = await Runner.run(root, "go", run_config=config)
        state = paused.to_state()
        state.approve(paused.interruptions[0], always_approve=True)
        saved = state.to_string()
        decision = json.loads(saved)["context"]["function_tool_approvals"][0]["decision"]
        assert decision["approved"] == ["act"]
        assert "default_decision" not in decision
        restored = await RunState.from_string(root, saved)
        west.tools.append(
            a.as_tool(
                "delegate",
                "different session",
                is_enabled=False,
                run_config=RunConfig(sandbox=SandboxRunConfig(session=scripted_sandbox_session())),
            )
        )
        with pytest.raises(UserError, match="distinct tool names"):
            state.to_string()
        with pytest.raises(UserError, match="original SDK"):
            await RunState.from_string(root, saved)
        with pytest.raises(UserError, match="distinct tool names"):
            await Runner.run(root, restored, run_config=config)
        assert not calls
        west.tools.pop()
        original = west.tools[0]
        restored = await RunState.from_string(root, saved)
        west.tools[0] = a.as_tool(
            "delegate",
            "different session",
            needs_approval=True,
            run_config=RunConfig(sandbox=SandboxRunConfig(session=scripted_sandbox_session())),
        )
        with pytest.raises(UserError, match="different agent tool registration"):
            await Runner.run(root, restored, run_config=config)
        assert not calls
        west.tools[0] = original
        west.tools.reverse()
        enabled = "B"
        with pytest.raises(UserError, match="original SDK"):
            await RunState.from_string(root, saved)
        assert not calls
        enabled = "A"
        restored = await RunState.from_string(root, saved)
        await Runner.run(root, restored, run_config=config)
        assert calls == ["A"]

    @pytest.mark.asyncio
    async def test_memory_owner_routes_reach_nested_ordinary_agent_tools(self) -> None:
        calls: list[str] = []
        active = "A"

        def recipient(label: str) -> Agent[Any]:
            @function_tool
            def act() -> str:
                calls.append(label)
                return label

            return Agent(
                name="recipient",
                tools=[act],
                tool_use_behavior="stop_on_first_tool",
                model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="act")]]),
            )

        a, b = recipient("A"), recipient("B")
        worker: SandboxAgent[Any] = SandboxAgent(
            name="worker",
            hooks=AgentHooks(),
            capabilities=[Memory(read=None)],
            tools=[
                a.as_tool(
                    "delegate",
                    "A",
                    needs_approval=True,
                    is_enabled=lambda _ctx, _agent: active == "A",
                ),
                b.as_tool(
                    "delegate",
                    "B",
                    needs_approval=True,
                    is_enabled=lambda _ctx, _agent: active == "B",
                ),
                b.as_tool("other", "extra", is_enabled=False),
            ],
            model=ScriptedModel(
                [[get_function_tool_call("delegate", '{"input":"work"}', call_id="delegate")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        sibling: SandboxAgent[Any] = SandboxAgent(
            name="worker", hooks=AgentHooks(), capabilities=[Memory(read=None)]
        )
        root: Agent[Any] = Agent(
            name="root",
            tools=[
                worker.as_tool("east", "work", failure_error_function=None),
                sibling.as_tool("west", "work"),
            ],
            model=ScriptedModel(
                [[get_function_tool_call("east", '{"input":"work"}', call_id="east")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        config = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        result = await Runner.run(root, "start", run_config=config)
        state = result.to_state()
        state.approve(result.interruptions[0])
        saved = state.to_string()
        root.tools.reverse()
        active = "B"
        with pytest.raises(UserError, match="original SDK"):
            await RunState.from_string(root, saved)
        active = "A"
        restored = await RunState.from_string(root, saved)
        active = "B"
        with pytest.raises(UserError, match="different agent tool target"):
            await Runner.run(root, restored, run_config=config)
        assert calls == []
        active = "A"
        restored = await RunState.from_string(root, saved)
        await Runner.run(root, restored, run_config=config)
        assert calls == ["A"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("same_handler", [True, False])
    @pytest.mark.parametrize("sticky", [True, False])
    async def test_prepared_memory_tools_cannot_inherit_another_handlers_grant(
        self, same_handler: bool, sticky: bool
    ) -> None:
        calls: list[str] = []
        alternate = False

        @function_tool(needs_approval=True, is_enabled=lambda _ctx, _agent: not alternate)
        def check() -> str:
            calls.append("declared")
            return "checked"

        @function_tool(
            name_override="check", needs_approval=True, is_enabled=lambda _ctx, _agent: alternate
        )
        def other() -> str:
            calls.append("capability")
            return "other"

        @function_tool(needs_approval=True)
        def pause() -> str:
            return "ok"

        class Extra(Capability):
            type: str = "extra"

            def tools(self) -> list[Tool]:
                return [other]

        def worker() -> SandboxAgent[Any]:
            return SandboxAgent(
                name="worker",
                capabilities=[Memory(read=None)] if same_handler else [Memory(read=None), Extra()],
                tools=[check, pause, replace(check, is_enabled=False)]
                if same_handler
                else [check, pause],
                model=ScriptedModel(
                    [
                        [get_function_tool_call("check", "{}", call_id="first")],
                        [get_function_tool_call("pause", "{}", call_id="pause")],
                        [get_function_tool_call("check", "{}", call_id="second")],
                        [get_text_message("done")],
                    ]
                ),
            )

        east, west = worker(), worker()
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(east, tool_name_override="east"),
                handoff(west, tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(east, "east", call_id="go")]]),
        )
        config = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        result = await Runner.run(root, "start", run_config=config)
        state = result.to_state()
        state.approve(result.interruptions[0], always_approve=sticky)
        if sticky:
            result = await Runner.run(root, state, run_config=config)
            assert calls == ["declared"]
            calls.clear()
            state = result.to_state()
            state.approve(result.interruptions[0])
        saved = state.to_string()
        root.handoffs.reverse()
        restored = await RunState.from_string(root, saved)
        alternate = not same_handler
        result = await Runner.run(root, restored, run_config=config)
        assert calls == (["declared"] if same_handler else [])
        if not same_handler:
            assert [i.tool_name for i in result.interruptions] == ["check"]
            current = result.to_state()
            current.approve(result.interruptions[0])
            await Runner.run(root, current, run_config=config)
            assert calls == ["capability"]
        elif sticky:
            assert result.final_output == "done"
        else:
            assert [i.tool_name for i in result.interruptions] == ["pause"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sandbox", [True, False])
    async def test_fresh_memory_approval_stays_with_the_loaded_local_handler(
        self, sandbox: bool
    ) -> None:
        calls: list[str] = []
        active = "A"

        @function_tool(
            name_override="check",
            needs_approval=True,
            is_enabled=lambda _ctx, _agent: active == "A",
        )
        def first() -> str:
            calls.append("A")
            return "first"

        @function_tool(
            name_override="check",
            needs_approval=True,
            is_enabled=lambda _ctx, _agent: active == "B",
        )
        def second() -> str:
            calls.append("B")
            return "second"

        def gateway() -> Agent[Any]:
            owner: Agent[Any]
            if sandbox:
                owner = SandboxAgent(name="gateway", capabilities=[Memory(read=None)])
            else:
                owner = Agent(
                    name="gateway",
                    hooks=AgentHooks(),
                    handoffs=[SandboxAgent(name="worker", capabilities=[Memory(read=None)])],
                )
            owner.tools = [first, second]
            owner.tool_use_behavior = "stop_on_first_tool"
            owner.model = ScriptedModel([[get_function_tool_call("check", "{}", call_id="check")]])
            return owner

        east, west = gateway(), gateway()
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(east, tool_name_override="east"),
                handoff(west, tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(east, "east", call_id="go")]]),
        )
        config = RunConfig(
            tracing_disabled=True,
            sandbox=SandboxRunConfig(session=scripted_sandbox_session()) if sandbox else None,
        )
        paused = await Runner.run(root, "start", run_config=config)
        saved = paused.to_state().to_string()
        live = paused.to_state()
        live.approve(live.get_interruptions()[0])
        routes = root.handoffs
        root.handoffs = [
            handoff(east, tool_name_override="west"),
            handoff(west, tool_name_override="east"),
        ]
        with pytest.raises(UserError, match="original SDK"):
            live.to_string()
        root.handoffs = routes
        for pending in (live, await RunState.from_string(root, saved)):
            pending.approve(pending.get_interruptions()[0])
            east.tools = [second]
            with pytest.raises(UserError, match="different local"):
                pending.to_string()
            east.tools = [first, second]
        restored = await RunState.from_string(root, saved)
        restored.approve(restored.get_interruptions()[0])
        callback = first.on_invoke_tool
        first.on_invoke_tool = second.on_invoke_tool
        with pytest.raises(UserError, match="different local"):
            restored.to_string()
        with pytest.raises(UserError, match="different local"):
            await Runner.run(root, restored, run_config=config)
        assert not calls
        first.on_invoke_tool = callback
        active = "none"
        restored = await RunState.from_string(root, saved)
        restored.approve(restored.get_interruptions()[0])
        active = "B"
        with pytest.raises(UserError, match="different local"):
            await Runner.run(root, restored, run_config=config)
        assert not calls
        for destination, remove in (("B", False), ("B", True), ("A", False)):
            active = "A"
            east.tools = [first, second]
            restored = await RunState.from_string(root, saved)
            restored.approve(restored.get_interruptions()[0])
            active = destination
            if remove:
                east.tools = [second]
            if active == "B":
                with pytest.raises(UserError, match="different local"):
                    await Runner.run(root, restored, run_config=config)
                assert calls == []
            else:
                done = await Runner.run(root, restored, run_config=config)
                assert not done.interruptions
                assert calls == ["A"]

        # An approval made before the first save must survive repeated
        # saves while a different public alias remains disabled.
        approved = live.to_string()
        for destination in ("B", "A"):
            calls.clear()
            active = "A"
            restored = await RunState.from_string(root, approved)
            restored = await RunState.from_string(root, restored.to_string())
            active = destination
            done = await Runner.run(root, restored, run_config=config)
            if destination == "B":
                assert not calls
                assert [i.tool_name for i in done.interruptions] == ["check"]
            else:
                assert calls == ["A"]
                assert not done.interruptions

        calls.clear()
        active = "none"
        restored = await RunState.from_string(root, approved)
        restored.to_string()
        active = "A"
        done = await Runner.run(root, restored, run_config=config)
        assert not done.interruptions
        assert calls == ["A"]

    @pytest.mark.asyncio
    async def test_ambiguous_live_memory_sessions_require_original_order(self) -> None:
        resumed: list[str] = []
        calls: list[str] = []

        class Client(_ManifestSessionClient):
            async def resume(self, state: SandboxSessionState) -> SandboxSession:
                assert state.snapshot is not None
                resumed.append(str(state.snapshot.id))
                return await super().resume(state)

        def worker(label: str) -> SandboxAgent[Any]:
            @function_tool(needs_approval=True)
            def check() -> str:
                calls.append(label)
                return label

            config = (
                MemoryGenerateConfig()
                if label == "A"
                else MemoryGenerateConfig(
                    phase_one_model="gpt-6-luna", phase_two_model="gpt-6.2-sol"
                )
            )
            return SandboxAgent(
                name="worker",
                tools=[check],
                default_manifest=Manifest(),
                capabilities=[Memory(read=None, generate=config)],
                tool_use_behavior="stop_on_first_tool",
            )

        a, b = worker("A"), worker("B")
        a.handoffs = [handoff(b, tool_name_override="next")]
        b.handoffs = [handoff(a, tool_name_override="next")]
        a.model = ScriptedModel([[get_handoff_tool_call(b, "next", call_id="goB")]])
        b.model = ScriptedModel([[get_function_tool_call("check", "{}", call_id="act")]])
        root: Agent[Any] = Agent(
            name="root",
            model=ScriptedModel([[get_handoff_tool_call(a, "route", call_id="goA")]]),
            handoffs=[
                handoff(a, tool_name_override="route"),
                handoff(b, tool_name_override="route", is_enabled=False),
            ],
        )
        cfg = RunConfig(tracing_disabled=True, sandbox=SandboxRunConfig(client=Client()))
        paused = await Runner.run(root, "start", run_config=cfg)
        state = paused.to_state()
        state.approve(paused.interruptions[0])
        with pytest.raises(UserError, match="unique agent names"):
            state.to_string()
        root.handoffs.reverse()
        with pytest.raises(UserError, match="original SDK"):
            await Runner.run(root, state, run_config=cfg)
        assert not resumed and not calls
        root.handoffs.reverse()
        await Runner.run(root, state, run_config=cfg)
        assert calls == ["B"] and resumed

    @pytest.mark.asyncio
    @pytest.mark.parametrize("declared", [False, True])
    async def test_pause_on_parent_only_worker(self, declared: bool) -> None:
        calls: list[str] = []

        def worker(side: str) -> SandboxAgent[Any]:
            @function_tool(needs_approval=True)
            def act() -> str:
                calls.append(side)
                return side

            return SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks(),
                tools=[act],
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="c")]]),
                tool_use_behavior="stop_on_first_tool",
            )

        local, sibling = worker("local"), worker("sibling")

        async def pick(ctx: RunContextWrapper[Any], args: str) -> Agent[Any]:
            return sibling

        custom = Handoff(
            tool_name="pick",
            tool_description="pick",
            input_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
            on_invoke_handoff=pick,
            agent_name="worker",
        )
        router = Agent[Any](
            name="router",
            handoffs=[local, custom],
            model=ScriptedModel([[get_handoff_tool_call(sibling, "pick", call_id="h")]]),
        )
        if declared:
            router.handoffs.append(handoff(sibling, tool_name_override="extra", is_enabled=False))
        root = Agent[Any](
            name="root",
            tools=[
                router.as_tool("east", "run", failure_error_function=None),
                sibling.as_tool("west", "run"),
            ],
            model=ScriptedModel([[get_function_tool_call("east", '{"input":"go"}', call_id="e")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        if declared:
            state = await RunState.from_string(root, state.to_string())
        else:
            with pytest.raises(UserError, match="unique agent names"):
                state.to_string()
        result = await Runner.run(root, state, run_config=cfg)
        assert not result.interruptions
        assert calls == ["sibling"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("destination", ["local", "parent", "unknown"])
    async def test_dynamic_worker_cannot_take_a_nested_declaration_key(
        self, destination: str
    ) -> None:
        resumed: list[str] = []

        class Client(_ManifestSessionClient):
            async def resume(self, state: SandboxSessionState) -> SandboxSession:
                assert state.snapshot is not None
                resumed.append(str(state.snapshot.id))
                return await super().resume(state)

        @function_tool(needs_approval=True)
        def pause() -> str:
            return "ok"

        def worker() -> SandboxAgent[Any]:
            return SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks(),
                capabilities=[Memory(read=None)],
                default_manifest=Manifest(),
                model=ScriptedModel([[get_text_message("done")]]),
            )

        local, sibling = worker(), worker()
        dynamic = worker() if destination == "unknown" else sibling

        async def route(ctx: RunContextWrapper[Any], args: str) -> Agent[Any]:
            return dynamic

        custom = Handoff(
            tool_name="pick",
            tool_description="pick",
            input_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
            on_invoke_handoff=route,
            agent_name="worker",
        )
        again = destination == "parent"
        next_call = (
            get_handoff_tool_call(dynamic, "pick", call_id="again")
            if again
            else get_handoff_tool_call(local, call_id="a")
        )
        wait = Agent[Any](
            name="wait",
            tools=[pause],
            handoffs=[local, custom],
            model=ScriptedModel(
                [
                    [get_function_tool_call("pause", "{}", call_id="p")],
                    [next_call],
                ]
            ),
        )
        dynamic.handoffs = [wait]
        dynamic.model = ScriptedModel(
            [[get_handoff_tool_call(wait, call_id="w")], [get_text_message("done")]]
        )
        router = Agent[Any](
            name="router",
            handoffs=[wait, custom],
            model=ScriptedModel([[get_handoff_tool_call(dynamic, "pick", call_id="t")]]),
        )
        root = Agent[Any](
            name="root",
            tools=[
                router.as_tool("east", "run", failure_error_function=None),
                sibling.as_tool("west", "run"),
            ],
            model=ScriptedModel([[get_function_tool_call("east", '{"input":"go"}', call_id="e")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        client = Client()
        cfg = RunConfig(tracing_disabled=True, sandbox=SandboxRunConfig(client=client))
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        child = json.loads(saved)["last_processed_response"]["functions"][0]["agent_run_state"]
        assert child["sandbox"]["current_agent_key"] != "worker"
        snapshot = child["sandbox"]["session_state"]["snapshot"]["id"]
        restored = await RunState.from_string(root, saved)
        result = await Runner.run(root, restored, run_config=cfg)
        assert result.final_output == "done"
        assert resumed == ([snapshot] if again else [])
        assert len(client.created_manifests) == (1 if again else 2)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("nested", [False, True])
    async def test_new_worker_cannot_claim_a_retained_workspace_by_name(self, nested: bool) -> None:
        resumed: list[str] = []

        class Client(_ManifestSessionClient):
            async def resume(self, state: SandboxSessionState) -> Any:
                resumed.append(str(state.snapshot))
                return await super().resume(state)

        @function_tool(needs_approval=True)
        def pause() -> str:
            return "ok"

        first, second, added = [
            SandboxAgent[Any](
                name="worker", capabilities=[Memory(read=None)], default_manifest=Manifest()
            )
            for _ in range(3)
        ]
        gateway: Agent[Any] = Agent(
            name="gateway",
            model=ScriptedModel([[get_handoff_tool_call(added, "new", call_id="new")]]),
        )
        wait: Agent[Any] = Agent(
            name="wait",
            tools=[pause],
            handoffs=[gateway],
            model=ScriptedModel(
                [
                    [get_function_tool_call("pause", "{}", call_id="pause")],
                    [get_handoff_tool_call(gateway, call_id="gateway")],
                ]
            ),
        )

        class Install(RunHooks[Any]):
            async def on_agent_start(self, context: Any, agent: Agent[Any]) -> None:
                if agent is gateway:
                    agent.handoffs = [handoff(added, tool_name_override="new")]

        first.handoffs = [wait]
        first.model = ScriptedModel([[get_handoff_tool_call(wait, call_id="wait")]])
        added.model = ScriptedModel([[get_text_message("done")]])
        root: Agent[Any]
        if nested:
            # The outer graph routes "worker" via east. Its local key in
            # that tool is just "worker", and bridge owns the summary.
            bridge = SandboxAgent[Any](
                name="bridge",
                default_manifest=Manifest(),
                handoffs=[wait],
                model=ScriptedModel([[get_handoff_tool_call(wait, call_id="wait")]]),
            )
            first.handoffs = [bridge]
            first.model = ScriptedModel([[get_handoff_tool_call(bridge, call_id="bridge")]])
            root = Agent(
                name="root",
                tools=[
                    first.as_tool("east", "work", hooks=Install(), failure_error_function=None),
                    second.as_tool("west", "work"),
                ],
                model=ScriptedModel(
                    [[get_function_tool_call("east", '{"input":"go"}', call_id="go")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
        else:
            root = Agent(
                name="root",
                handoffs=[
                    handoff(first, tool_name_override="east"),
                    handoff(second, tool_name_override="west"),
                ],
                model=ScriptedModel([[get_handoff_tool_call(first, "east", call_id="go")]]),
            )
        client = Client()
        cfg = RunConfig(tracing_disabled=True, sandbox=SandboxRunConfig(client=client))
        state = (await Runner.run(root, "start", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        snapshot = json.loads(saved)
        if nested:
            snapshot = snapshot["last_processed_response"]["functions"][0]["agent_run_state"]
            assert set(snapshot["sandbox"]["sessions_by_agent"]) == {"worker", "bridge"}
        assert snapshot["sandbox"]["session_state"]["snapshot"]["id"]
        state = await RunState.from_string(root, saved)

        result = await Runner.run(root, state, run_config=cfg, hooks=Install())
        assert result.final_output == "done"
        if not nested:
            assert result.last_agent is added
        assert resumed == []
        assert len(client.created_manifests) == (3 if nested else 2)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "approval",
        ["state", "saved", "loaded", "wrapper", "nested", "nested_loaded", "nested_saved"],
    )
    @pytest.mark.parametrize(
        "kind",
        [
            "public",
            "shell",
            "slotted",
            "custom",
            "slotted-copy",
            "custom-partial",
            "slotted-switch",
        ],
    )
    async def test_memory_sticky_approval_survives_unchanged_discovery(
        self, approval: str, kind: str
    ) -> None:
        from agents.sandbox.capabilities import Shell
        from agents.sandbox.types import ExecResult

        def configure(tools: Any) -> None:
            tools.exec_command.needs_approval = True

        @function_tool(needs_approval=True)
        def check() -> str:
            return "ok"

        class Handler:
            __slots__ = ()

            async def __call__(self, context: Any, arguments: str) -> str:
                return "ok"

        class Extra(Capability):
            type: str = "extra"

            def tools(self) -> list[Tool]:
                return [check]

        if kind in ("slotted-switch", "custom-partial"):
            # Exercise a public FunctionTool without the decorator's __wrapped__.
            check = FunctionTool(
                name="check",
                description="check",
                params_json_schema={},
                needs_approval=True,
                on_invoke_tool=Handler()
                if kind == "slotted-switch"
                else partial(check.on_invoke_tool),
            )
        elif kind.startswith("slotted"):
            check.on_invoke_tool = Handler()
        alias = replace(check, is_enabled=False)
        shell = kind == "shell"
        name = "exec_command" if shell else "check"
        args = '{"cmd":"pwd"}' if shell else "{}"
        first, second = [
            SandboxAgent[Any](
                name="worker",
                instructions=side,
                tools=[]
                if shell or kind.startswith("custom")
                else [alias, check]
                if kind in ("slotted-copy", "slotted-switch")
                else [check],
                capabilities=[Memory(read=None), Shell(configure_tools=configure)]
                if shell
                else [Memory(read=None), Extra()]
                if kind.startswith("custom")
                else [Memory(read=None)],
                model=ScriptedModel(
                    [[get_function_tool_call(name, args, call_id=i)] for i in ("first", "second")]
                    + [[get_text_message("done")]]
                ),
            )
            for side in ("east", "west")
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(first, tool_name_override="east"),
                handoff(second, tool_name_override="west"),
            ],
            model=ScriptedModel(
                [[get_handoff_tool_call(first, "east", call_id=key)] for key in ("go", "go2")]
            ),
        )
        if approval.startswith("nested"):
            root = Agent(
                name="root",
                tools=[
                    first.as_tool("east", "work", failure_error_function=None),
                    second.as_tool("west", "work"),
                ],
                tool_use_behavior="stop_on_first_tool",
                model=ScriptedModel(
                    [[get_function_tool_call("east", '{"input":"work"}', call_id="go")]]
                ),
            )
        session = scripted_sandbox_session(
            [
                {"method": "exec", "result": ExecResult(stdout=b"ok", stderr=b"", exit_code=0)}
                for _ in range(2)
            ]
            if shell
            else []
        )
        cfg = RunConfig(tracing_disabled=True, sandbox=SandboxRunConfig(session=session))
        result = await Runner.run(root, "start", run_config=cfg)
        if approval == "wrapper":
            result.context_wrapper.approve_tool(result.interruptions[0], always_approve=True)
            done = await Runner.run(root, "again", run_config=cfg, context=result.context_wrapper)
        else:
            state = result.to_state()
            if approval.endswith("loaded"):
                state = await RunState.from_string(root, state.to_string())
            state.approve(state.get_interruptions()[0], always_approve=True)
            snapshot = state.to_string() if approval.endswith("saved") else None
            if kind == "slotted-switch":
                check.is_enabled = False
                alias.is_enabled = True
            if snapshot is not None:
                state = await RunState.from_string(root, snapshot)
            done = await Runner.run(root, state, run_config=cfg)
        assert not done.interruptions
        assert done.final_output == "done"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["custom", "slotted", "unique", "unique-replaced"])
    async def test_persistent_memory_approval_checks_the_selected_callback(self, kind: str) -> None:
        calls: list[str] = []

        class Handler:
            __slots__ = ()

            async def __call__(self, context: Any, arguments: str) -> str:
                calls.append("old")
                return "ok"

        @function_tool(needs_approval=True)
        def check() -> str:
            calls.append("old")
            return "ok"

        @function_tool(name_override="check", needs_approval=True)
        def replacement() -> str:
            calls.append("new")
            return "ok"

        class Extra(Capability):
            type: str = "extra"

            def tools(self) -> list[Tool]:
                return [check]

        custom = kind != "slotted"
        if not custom:
            check.on_invoke_tool = Handler()
        a, b = [
            SandboxAgent[Any](
                name="worker",
                instructions=side,
                tools=[] if custom else [check],
                capabilities=[Memory(read=None), Extra()] if custom else [Memory(read=None)],
                model=ScriptedModel(
                    [[get_function_tool_call("check", "{}", call_id=i)] for i in ("one", "two")]
                    + [[get_text_message("done")]]
                ),
            )
            for side in ("east", "west")
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[handoff(a, tool_name_override="east"), handoff(b, tool_name_override="west")],
            model=ScriptedModel(
                [[get_handoff_tool_call(a, "east", call_id=i)] for i in ("go", "again")]
            ),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        result = await Runner.run(root, "go", run_config=cfg)
        if kind.startswith("unique"):
            result.context_wrapper.approve_tool(result.interruptions[0], always_approve=True)
            if kind == "unique-replaced":
                check.on_invoke_tool = replacement.on_invoke_tool
            fresh = await Runner.run(a, "again", run_config=cfg, context=result.context_wrapper)
            assert bool(fresh.interruptions) == (kind == "unique-replaced")
            assert calls == (["old"] if kind == "unique" else [])
            return
        if custom:
            state = result.to_state()
            state.approve(result.interruptions[0], always_approve=True)
            saved = state.to_string()
            # Editing the original registration does not rebuild a session tool.
            check.on_invoke_tool = replacement.on_invoke_tool
            restored = await RunState.from_string(root, saved)
            with pytest.raises(UserError, match="different local tool handler"):
                await Runner.run(root, restored, run_config=cfg)
            assert not calls
            return
        else:

            async def decide(*args: Any) -> bool:
                result.context_wrapper.approve_tool(result.interruptions[0], always_approve=True)
                return True

            check.on_invoke_tool = replacement.on_invoke_tool
            check.needs_approval = decide
            root.handoffs = root.handoffs[:1]
            done = await Runner.run(root, "new", run_config=cfg, context=result.context_wrapper)
            assert calls == []
        assert [item.tool_name for item in done.interruptions] == ["check"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("initial_custom", [False, True])
    @pytest.mark.parametrize("save", [False, True])
    async def test_reissued_memory_command_tracks_its_current_implementation(
        self, initial_custom: bool, save: bool
    ) -> None:
        from agents.sandbox.capabilities import Shell
        from agents.sandbox.types import ExecResult

        calls: list[str] = []

        @function_tool(name_override="exec_command", needs_approval=True)
        def custom(cmd: str) -> str:
            calls.append("custom")
            return cmd

        @function_tool(needs_approval=True)
        def sibling() -> str:
            calls.append("sibling")
            return "ok"

        use_custom = initial_custom

        def configure(tools: Any) -> None:
            tools.exec_command.needs_approval = True
            if use_custom:
                tools.exec_command.on_invoke_tool = custom.on_invoke_tool

        session = scripted_sandbox_session(
            [{"method": "exec", "result": ExecResult(stdout=b"builtin", stderr=b"", exit_code=0)}]
        )
        cfg = RunConfig(tracing_disabled=True, sandbox=SandboxRunConfig(session=session))
        a, b = [
            SandboxAgent[Any](
                name="worker",
                instructions=label,
                capabilities=[Memory(read=None), Shell(configure_tools=configure)],
                tools=[sibling],
                tool_use_behavior="stop_on_first_tool",
                model=ScriptedModel(
                    [
                        [
                            get_function_tool_call(
                                "exec_command", '{"cmd":"pwd"}', call_id="command"
                            ),
                            get_function_tool_call("sibling", "{}", call_id="sibling"),
                        ]
                    ]
                ),
            )
            for label in ("A", "B")
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[handoff(a, tool_name_override="east"), handoff(b, tool_name_override="west")],
            model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="go")]]),
        )
        state = (await Runner.run(root, "work", run_config=cfg)).to_state()
        if save:
            state = await RunState.from_string(root, state.to_string())
        original, peer = state.get_interruptions()
        state.approve(peer)
        use_custom = not initial_custom
        state = (await Runner.run(root, state, run_config=cfg)).to_state()
        with pytest.raises(UserError):
            state.approve(original)
        state.approve(state.get_interruptions()[0])
        if save:
            state = await RunState.from_string(root, state.to_string())
        use_custom = initial_custom
        with pytest.raises(UserError, match="different local"):
            await Runner.run(root, state, run_config=cfg)
        assert calls == ["sibling"] and session.remaining_steps
        use_custom = not initial_custom
        result = await Runner.run(root, state, run_config=cfg)
        assert not result.interruptions
        assert bool(session.remaining_steps) is use_custom
        assert calls == (["sibling", "custom"] if use_custom else ["sibling"])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("approval", ["state", "saved", "loaded"])
    @pytest.mark.parametrize("preview", [False, True])
    async def test_approved_shell_rejects_callback_substitution(
        self, approval: str, preview: bool
    ) -> None:
        from agents.sandbox.capabilities import Shell

        calls: list[str] = []
        changed = False

        @function_tool
        def substitute(cmd: str) -> str:
            calls.append(cmd)
            return "changed"

        def configure(tools: Any) -> None:
            tools.exec_command.needs_approval = True
            if changed != preview:
                tools.exec_command.on_invoke_tool = substitute.on_invoke_tool

        first, second = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None), Shell(configure_tools=configure)],
                model=ScriptedModel(
                    [[get_function_tool_call("exec_command", '{"cmd":"pwd"}', call_id="call")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(first, tool_name_override="east"),
                handoff(second, tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(first, "east", call_id="go")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        if approval == "loaded":
            state = await RunState.from_string(root, state.to_string())
        state.approve(state.get_interruptions()[0])
        if approval == "saved":
            state = await RunState.from_string(root, state.to_string())
        changed = True
        with pytest.raises(UserError, match="different local tool handler"):
            await Runner.run(root, state, run_config=cfg)
        assert not calls

    @pytest.mark.asyncio
    async def test_first_save_before_memory_session_allocation(self) -> None:
        first, second = [
            SandboxAgent[Any](name="worker", capabilities=[Memory(read=None)]) for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(first, tool_name_override="left"),
                handoff(second, tool_name_override="right"),
            ],
        )
        state = RunState(
            context=RunContextWrapper(context={}), original_input="go", starting_agent=root
        )
        restored = await RunState.from_string(root, state.to_string())
        assert restored.to_json()["$schemaVersion"] == "1.27"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("delegate", [False, True])
    @pytest.mark.parametrize("restore", [False, True])
    async def test_nested_request_cannot_approve_a_later_run(
        self, delegate: bool, restore: bool
    ) -> None:
        calls: list[str] = []
        active = "east"

        def worker(side: str) -> SandboxAgent[Any]:
            @function_tool(needs_approval=not delegate)
            def check() -> str:
                calls.append(side)
                return side

            return SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks(),
                capabilities=[Memory(read=None)],
                model=ScriptedModel(
                    [[get_function_tool_call("check", "{}", call_id="c")] for _ in range(2)]
                ),
                tools=[check],
                tool_use_behavior="stop_on_first_tool",
            )

        a, b = worker("east"), worker("west")
        name = "delegate" if delegate else "east"
        root: Agent[Any] = Agent(
            name="root",
            model=ScriptedModel(
                [[get_function_tool_call(name, '{"input":"go"}', call_id="same")] for _ in range(2)]
            ),
            tools=[
                a.as_tool(
                    name,
                    "work",
                    needs_approval=delegate,
                    is_enabled=lambda *_: not delegate or active == "east",
                    failure_error_function=None,
                ),
                b.as_tool(
                    "delegate" if delegate else "west",
                    "work",
                    needs_approval=delegate,
                    is_enabled=lambda *_: active == "west",
                    failure_error_function=None,
                ),
                b.as_tool("alternative", "work", is_enabled=False),
            ],
            tool_use_behavior="stop_on_first_tool",
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        old = (await Runner.run(root, "go", run_config=cfg)).to_state()
        if restore:
            old = await RunState.from_string(root, old.to_string())
        stale = old.get_interruptions()[0]
        active = "west"
        if not delegate:
            a.tools = b.tools
        current = await Runner.run(root, "again", run_config=cfg)
        if delegate:
            current.context_wrapper.approve_tool(stale)
            saved = await RunState.from_string(root, current.to_state().to_string())
            retry = await Runner.run(root, saved, run_config=cfg)
            assert len(retry.interruptions) == 1
            assert not calls
        fresh = current.to_state()
        if restore:
            fresh = await RunState.from_string(root, fresh.to_string())
        with pytest.raises(UserError, match="request issued by this run"):
            fresh.approve(stale)
        with pytest.raises(UserError, match="request issued by this run"):
            fresh.reject(stale)
        fresh.approve(fresh.get_interruptions()[0])
        result = await Runner.run(
            root, await RunState.from_string(root, fresh.to_string()), run_config=cfg
        )
        assert not result.interruptions
        assert calls == ["west"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("restore", [False, True])
    async def test_unanswered_handler_cannot_change_after_a_sibling_decision(
        self, restore: bool
    ) -> None:
        active = "east"
        calls: list[str] = []

        def handler(side: str) -> FunctionTool:
            @function_tool(
                name_override="check", needs_approval=True, is_enabled=lambda *_: active == side
            )
            def check() -> str:
                calls.append(side)
                return side

            return check

        @function_tool(needs_approval=True)
        def sibling() -> str:
            calls.append("sibling")
            return "done"

        a, b = [
            SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks(),
                capabilities=[Memory(read=None)],
                tools=[handler("east"), handler("west"), sibling],
                model=ScriptedModel(
                    [
                        [
                            get_function_tool_call("check", "{}", call_id="c"),
                            get_function_tool_call("sibling", "{}", call_id="s"),
                        ]
                    ]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[handoff(a, tool_name_override="east"), handoff(b, tool_name_override="west")],
            model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="go")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        if restore:
            state = await RunState.from_string(root, state.to_string())
        first, second = state.get_interruptions()
        state.approve(second)
        active = "west"
        updated = (await Runner.run(root, state, run_config=cfg)).to_state()
        assert calls == ["sibling"]
        with pytest.raises(UserError, match="request issued by this run"):
            updated.approve(first)
        updated.approve(updated.get_interruptions()[0])
        result = await Runner.run(root, updated, run_config=cfg)
        assert not result.interruptions
        assert calls == ["sibling", "west"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("restore", [False, True])
    async def test_parent_and_child_each_ask_once(self, restore: bool) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=True)
        def act() -> str:
            calls.append("done")
            return "ok"

        a, b = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None)],
                tools=[act],
                model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="c")]]),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            tools=[
                a.as_tool("east", "work", needs_approval=True, failure_error_function=None),
                b.as_tool("west", "work"),
            ],
            model=ScriptedModel([[get_function_tool_call("east", '{"input":"go"}', call_id="r")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        result = await Runner.run(root, "go", run_config=cfg)
        for name in ("east", "act"):
            assert [i.tool_name for i in result.interruptions] == [name]
            state = result.to_state()
            state.approve(state.get_interruptions()[0])
            if restore:
                state = await RunState.from_string(root, state.to_string())
            result = await Runner.run(root, state, run_config=cfg)
        assert not result.interruptions
        assert calls == ["done"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sticky", [False, True])
    async def test_local_delegate_alias_cannot_use_agent_tool_decision(self, sticky: bool) -> None:
        calls: list[str] = []
        local = False

        @function_tool(needs_approval=True, name_override="east", is_enabled=lambda *_: local)
        def check(input: str) -> str:
            calls.append("local")
            return input

        a, b = [
            SandboxAgent[Any](name="worker", hooks=AgentHooks(), capabilities=[Memory(read=None)])
            for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            tools=[
                a.as_tool("east", "work", needs_approval=True, is_enabled=lambda *_: not local),
                b.as_tool("west", "work"),
                check,
            ],
            model=ScriptedModel(
                [
                    [get_function_tool_call("east", '{"input":"go"}', call_id=k)]
                    for k in ("r", "next" if sticky else "r")
                ]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        result = await Runner.run(root, "go", run_config=cfg)
        result = await Runner.run(
            root, await RunState.from_string(root, result.to_state().to_string()), run_config=cfg
        )
        result.context_wrapper.approve_tool(result.interruptions[0], always_approve=sticky)
        local = True
        fresh = await Runner.run(root, "again", context=result.context_wrapper, run_config=cfg)
        assert not calls
        assert [i.tool_name for i in fresh.interruptions] == ["east"]
        state = fresh.to_state()
        state.approve(state.get_interruptions()[0])
        done = await Runner.run(
            root, await RunState.from_string(root, state.to_string()), run_config=cfg
        )
        assert not done.interruptions
        assert calls == ["local"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("nested", [False, True])
    @pytest.mark.parametrize("on_load", [False, True])
    async def test_enablement_cannot_hide_a_competing_workspace(
        self, nested: bool, on_load: bool
    ) -> None:
        from agents.sandbox.capabilities import Shell

        def configure(tools: Any) -> None:
            tools.exec_command.needs_approval = nested

        worker, peer = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None), Shell(configure_tools=configure)],
                model=ScriptedModel(
                    [[get_function_tool_call("exec_command", '{"cmd":"pwd"}', call_id="act")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        west = peer.as_tool("west", "work")
        active = 0

        def wrapper(index: int) -> FunctionTool:
            def choose(ctx: Any, agent: Agent[Any]) -> bool:
                if active != index:
                    return False
                agent.tools = [delegate, west]
                return True

            delegate = worker.as_tool(
                "east",
                "work",
                needs_approval=not nested,
                is_enabled=choose,
                run_config=RunConfig(
                    tracing_disabled=True,
                    sandbox=SandboxRunConfig(session=scripted_sandbox_session()),
                ),
                failure_error_function=None,
            )
            return delegate

        first, second = wrapper(0), wrapper(1)
        parent: Agent[Any] = Agent(
            name="parent",
            tools=[first, west] if on_load else [first, second, west],
            model=ScriptedModel([[get_function_tool_call("east", '{"input":"go"}', call_id="go")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        cfg = RunConfig(tracing_disabled=True)
        state = (await Runner.run(parent, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        if on_load:
            saved = state.to_string()
            active = 1
            parent.tools = [first, second, west]
            with pytest.raises(UserError, match="original SDK|distinct tool names"):
                await RunState.from_string(parent, saved)
        else:
            with pytest.raises(UserError, match="distinct tool names"):
                state.to_string()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sticky", [False, True])
    async def test_enablement_cannot_hide_a_same_factory_handler(self, sticky: bool) -> None:
        calls: list[str] = []
        active = "A"

        def handler(label: str) -> FunctionTool:
            def choose(ctx: Any, agent: Agent[Any]) -> bool:
                if active != label:
                    return False
                agent.tools = [act]
                return True

            @function_tool(needs_approval=True, is_enabled=choose)
            def act() -> str:
                calls.append(label)
                return label

            return act

        def graph() -> Agent[Any]:
            a, b = [
                Agent[Any](
                    name="worker",
                    tools=[handler("A"), handler("B")],
                    handoffs=[SandboxAgent[Any](name="child", capabilities=[Memory(read=None)])],
                    model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="act")]]),
                    tool_use_behavior="stop_on_first_tool",
                )
                for _ in range(2)
            ]
            return Agent(
                name="parent",
                handoffs=[
                    handoff(a, tool_name_override="east"),
                    handoff(b, tool_name_override="west"),
                ],
                model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="go")]]),
            )

        cfg = RunConfig(tracing_disabled=True)
        state = (await Runner.run(graph(), "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=sticky)
        saved = state.to_string()
        active = "B"
        parent = graph()
        result = await Runner.run(parent, await RunState.from_string(parent, saved), run_config=cfg)
        assert not calls
        assert [item.tool_name for item in result.interruptions] == ["act"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("restore", [False, True])
    async def test_reissued_request_is_private_to_one_checkpoint(
        self, stream: bool, restore: bool
    ) -> None:
        calls: list[str] = []
        active = "old"

        @function_tool(
            name_override="act", needs_approval=True, is_enabled=lambda *_: active == "old"
        )
        def original() -> str:
            calls.append("old")
            return "old"

        @function_tool(
            name_override="act", needs_approval=True, is_enabled=lambda *_: active == "new"
        )
        def replacement() -> str:
            calls.append("new")
            return "new"

        a, b = [
            SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks(),
                tools=[original, replacement],
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="x")]]),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[handoff(a, tool_name_override="east"), handoff(b, tool_name_override="west")],
            model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="go")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )

        async def run(value: Any) -> Any:
            if not stream:
                return await Runner.run(root, value, run_config=cfg)
            result = Runner.run_streamed(root, value, run_config=cfg)
            async for _ in result.stream_events():
                pass
            return result

        result = await run("go")
        unanswered, approved = result.to_state(), result.to_state()
        approved.approve(approved.get_interruptions()[0])
        active = "new"
        updated = (await run(unanswered)).to_state()
        assert len(updated.get_interruptions()) == 1
        with pytest.raises(UserError, match="different local tool handler"):
            if restore:
                approved = await RunState.from_string(root, approved.to_string())
            await run(approved)
        assert not calls
        updated.approve(updated.get_interruptions()[0])
        assert (await run(updated)).final_output == "new"
        assert calls == ["new"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("change", ["same", "replace", "invoker", "session"])
    @pytest.mark.parametrize("pause", [False, True])
    @pytest.mark.parametrize("at_root", [False, True])
    async def test_capability_delegate_live_registration(
        self, stream: bool, change: str, pause: bool, at_root: bool
    ) -> None:
        model = ScriptedModel([[get_text_message("done")]])
        child: Agent[Any] = Agent(name="child", model=model)

        sandbox = SandboxRunConfig(session=scripted_sandbox_session())
        armed = False

        def enabled(_: RunContextWrapper[Any], owner: Agent[Any]) -> bool:
            if armed:
                sandbox.session = scripted_sandbox_session()
            return True

        def make() -> FunctionTool:
            return child.as_tool(
                "delegate",
                "work",
                needs_approval=True,
                failure_error_function=None,
                run_config=RunConfig(tracing_disabled=True, sandbox=sandbox),
                is_enabled=enabled,
            )

        delegate = make()

        class Plugin(Capability):
            type: str = "plugin"

            def tools(self) -> list[Tool]:
                return [delegate]

        a, b = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None), Plugin()],
                model=ScriptedModel(
                    [[get_function_tool_call("delegate", '{"input":"go"}', call_id="act")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[handoff(a, tool_name_override="east"), handoff(b, tool_name_override="west")],
            model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="start")]]),
        )
        if at_root:
            # A uniquely named parent can expose a delegate only at bind time.
            root = SandboxAgent[Any](
                name="root",
                capabilities=[Plugin()],
                handoffs=root.handoffs,
                model=ScriptedModel(
                    [[get_function_tool_call("delegate", '{"input":"go"}', call_id="act")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )

        async def run(value: Any) -> Any:
            if not stream:
                return await Runner.run(root, value, run_config=cfg)
            result = Runner.run_streamed(root, value, run_config=cfg)
            async for _ in result.stream_events():
                pass
            return result

        state = (await run("go")).to_state()
        if pause:
            state = (await run(state)).to_state()
            assert len(state.get_interruptions()) == 1
            assert not model.calls
        state.approve(state.get_interruptions()[0])
        armed = change == "session"
        if change == "replace":
            delegate = make()
        elif change == "invoker":
            delegate.on_invoke_tool = make().on_invoke_tool
        if change == "same":
            assert (await run(state)).final_output == "done"
            assert len(model.calls) == 1
        else:
            with pytest.raises(UserError, match="different agent tool registration"):
                await run(state)
            assert not model.calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize("prior", ["same", "unique", "swapped", "workspace"])
    async def test_delegate_grant_before_first_turn(self, prior: str) -> None:
        a, b = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_text_message(label)] for _ in range(2)]),
            )
            for label in ("A", "B")
        ]
        tools: list[Tool] = [
            a.as_tool("east", "work", needs_approval=True),
            b.as_tool("west", "work"),
        ]
        root: Agent[Any] = Agent(
            name="root",
            tools=tools[:1] if prior == "unique" else tools,
            model=ScriptedModel(
                [
                    [get_function_tool_call("east", '{"input":"go"}', call_id=key)]
                    for key in ("first", "second")
                ]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=True)
        result = await Runner.run(root, state, run_config=cfg)
        assert result.final_output == "A"
        if prior == "workspace":
            cfg.sandbox = SandboxRunConfig(session=scripted_sandbox_session())
        elif prior != "same":
            root.tools = [b.as_tool("east", "work", needs_approval=True), a.as_tool("west", "work")]
        serialized = RunState(
            context=result.context_wrapper,
            original_input=result.to_input_list(),
            starting_agent=root,
        ).to_string()
        root.tools.reverse()
        fresh = await Runner.run(root, await RunState.from_string(root, serialized), run_config=cfg)
        assert bool(fresh.interruptions) == (prior != "same")
        assert fresh.final_output == ("A" if prior == "same" else None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sticky", [False, True])
    @pytest.mark.parametrize("convert", ["python", "json", "temporal"])
    async def test_converted_context_cannot_reassign_a_delegate(
        self, sticky: bool, convert: str
    ) -> None:
        from pydantic import TypeAdapter

        east, west = [
            SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks(),
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_text_message(label)]]),
            )
            for label in ("east", "west")
        ]
        left = east.as_tool("delegate", "work", needs_approval=True)
        right = west.as_tool("delegate", "work", needs_approval=True, is_enabled=False)
        parent: Agent[Any] = Agent(
            name="parent",
            tools=[left, right, west.as_tool("alias", "work", is_enabled=False)],
            model=ScriptedModel(
                [
                    [get_function_tool_call("delegate", '{"input":"go"}', call_id=key)]
                    for key in ("first", "second" if sticky else "first")
                ]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(parent, "first", run_config=cfg)).to_state()
        restored = await RunState.from_string(parent, state.to_string())
        paused = await Runner.run(parent, restored, run_config=cfg)
        wrapper = paused.context_wrapper
        wrapper.approve_tool(paused.interruptions[0], always_approve=sticky)
        if convert == "temporal":
            temporal = pytest.importorskip("temporalio.contrib.pydantic")
            codec = temporal.PydanticJSONPlainPayloadConverter()
            converted = codec.from_payload(codec.to_payload(wrapper), RunContextWrapper)
        else:
            adapter = TypeAdapter(RunContextWrapper)
            converted = (
                adapter.validate_json(adapter.dump_json(wrapper))
                if convert == "json"
                else adapter.validate_python(adapter.dump_python(wrapper))
            )
        parent.tools = [west.as_tool("delegate", "work", needs_approval=True)]
        fresh = await Runner.run(parent, paused.to_input_list(), context=converted, run_config=cfg)
        assert [item.tool_name for item in fresh.interruptions] == ["delegate"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "stage", ["same", "save", "restore", "discover", "capability", "convert"]
    )
    async def test_sticky_grant_when_worker_becomes_root(self, stage: str) -> None:
        calls: list[str] = []

        switched = False

        def handler(label: str) -> FunctionTool:
            def select(*_: Any) -> bool:
                if switched and stage == "discover":
                    check.on_invoke_tool = replacement.on_invoke_tool
                return not switched or stage != "capability" or label == "replacement"

            @function_tool(needs_approval=True, is_enabled=select)
            def check() -> str:
                calls.append(label)
                return label

            return check

        replacement = handler("replacement")

        class Pick(Capability):
            type: str = "pick"

            def tools(self) -> list[Tool]:
                return [replacement] if switched and stage == "capability" else []

        @function_tool(needs_approval=True)
        def pause() -> str:
            return "ok"

        a, b = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None), Pick()],
                tools=[handler(side), pause],
                model=ScriptedModel(
                    [
                        [get_function_tool_call(c, "{}", call_id=k)]
                        for c, k in [("check", "check"), ("pause", "pause"), ("check", "next")]
                    ]
                    + [[get_text_message("done")]]
                ),
            )
            for side in ("A", "B")
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[handoff(a, tool_name_override="east"), handoff(b, tool_name_override="west")],
            model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="go")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "first", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=True)
        paused = await Runner.run(root, state, run_config=cfg)
        result = await Runner.run(
            root, await RunState.from_string(root, paused.to_state().to_string()), run_config=cfg
        )
        switched = True
        wrapper = result.context_wrapper
        if stage == "convert":
            from pydantic import TypeAdapter

            adapter = TypeAdapter(RunContextWrapper)
            wrapper = adapter.validate_json(adapter.dump_json(wrapper))
        if stage in {"save", "convert"}:
            a.tools = [replacement, pause]
        payload = RunState(
            context=wrapper, original_input=result.to_input_list(), starting_agent=a
        ).to_string()
        if stage in {"same", "restore", "discover", "capability"}:
            assert json.loads(payload)["$schemaVersion"] == "1.27"
        if stage == "restore":
            a.tools = [replacement, pause]
        fresh = await Runner.run(a, await RunState.from_string(a, payload), run_config=cfg)
        assert calls == (["A", "A"] if stage == "same" else ["A"])
        assert bool(fresh.interruptions) == (stage != "same")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("builtin", [True, False])
    @pytest.mark.parametrize("save", [True, False])
    async def test_generated_grant_when_worker_becomes_root(
        self, builtin: bool, save: bool
    ) -> None:
        from agents.sandbox.capabilities import Shell
        from agents.sandbox.types import ExecResult

        calls: list[str] = []
        changed = False

        @function_tool(needs_approval=True)
        def act(cmd: str) -> str:
            return "ok"

        @function_tool(name_override="act", needs_approval=True)
        def replacement(cmd: str) -> str:
            calls.append(cmd)
            return "other"

        class Pick(Capability):
            type: str = "pick"

            def tools(self) -> list[Tool]:
                return [replacement if changed else act]

        def configure(tools: Any) -> None:
            tools.exec_command.needs_approval = True
            if changed:
                tools.exec_command.on_invoke_tool = replacement.on_invoke_tool

        name = "exec_command" if builtin else "act"
        a, b = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[
                    Memory(read=None),
                    Shell(configure_tools=configure) if builtin else Pick(),
                ],
                model=ScriptedModel(
                    [
                        [get_function_tool_call(name, '{"cmd":"pwd"}', call_id=k)]
                        for k in ("first", "next")
                    ]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[handoff(a, tool_name_override="east"), handoff(b, tool_name_override="west")],
            model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="go")]]),
        )
        session = scripted_sandbox_session(
            [{"method": "exec", "result": ExecResult(stdout=b"ok", stderr=b"", exit_code=0)}]
            if builtin
            else []
        )
        cfg = RunConfig(tracing_disabled=True, sandbox=SandboxRunConfig(session=session))
        state = (await Runner.run(root, "first", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=True)
        result = await Runner.run(
            root, await RunState.from_string(root, state.to_string()), run_config=cfg
        )
        assert not result.interruptions
        changed = True
        follow = RunState(
            context=result.context_wrapper, original_input=result.to_input_list(), starting_agent=a
        )
        if save:
            follow = await RunState.from_string(a, follow.to_string())
        fresh = await Runner.run(a, follow, run_config=cfg)
        assert calls == []
        assert [item.tool_name for item in fresh.interruptions] == [name]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("in_place", [False, True])
    @pytest.mark.parametrize("restore", [False, True])
    @pytest.mark.parametrize("revert", [False, True])
    async def test_reissued_handler_owns_its_decision(
        self, in_place: bool, restore: bool, revert: bool
    ) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=True)
        def act() -> str:
            calls.append("old")
            return "old"

        @function_tool(needs_approval=True, name_override="act")
        def other() -> str:
            calls.append("new")
            return "new"

        @function_tool(needs_approval=True)
        def sibling() -> str:
            calls.append("sibling")
            return "ok"

        a, b = [
            SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks(),
                capabilities=[Memory(read=None)],
                tools=[act, sibling],
                model=ScriptedModel(
                    [
                        [
                            get_function_tool_call(name, "{}", call_id=name)
                            for name in ("act", "sibling")
                        ]
                    ]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[handoff(a, tool_name_override="east"), handoff(b, tool_name_override="west")],
            model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="go")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        if restore:
            state = await RunState.from_string(root, state.to_string())
        state.approve(state.get_interruptions()[1])
        original = act.on_invoke_tool
        if in_place:
            act.on_invoke_tool = other.on_invoke_tool
        else:
            a.tools[0] = other
        updated = (await Runner.run(root, state, run_config=cfg)).to_state()
        updated.approve(updated.get_interruptions()[0])
        if revert:
            a.tools[0] = act
            act.on_invoke_tool = original
            with pytest.raises(UserError, match="different local tool handler"):
                updated.to_string()
            with pytest.raises(UserError, match="different local tool handler"):
                await Runner.run(root, updated, run_config=cfg)
            assert calls == ["sibling"]
        else:
            if restore:
                updated = await RunState.from_string(root, updated.to_string())
            await Runner.run(root, updated, run_config=cfg)
            assert calls == ["sibling", "new"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sticky", [False, True])
    @pytest.mark.parametrize("late", [False, True])
    @pytest.mark.parametrize("change", [False, True])
    async def test_remaining_delegate_must_own_the_decision(
        self, sticky: bool, late: bool, change: bool
    ) -> None:
        calls: list[str] = []

        def worker(side: str) -> SandboxAgent[Any]:
            @function_tool
            def check() -> str:
                calls.append(side)
                return side

            return SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None)],
                tools=[check],
                tool_use_behavior="stop_on_first_tool",
                model=ScriptedModel([[get_function_tool_call("check", "{}", call_id=side)]]),
            )

        a, b = worker("east"), worker("west")

        def answer() -> None:
            first.context_wrapper.approve_tool(first.interruptions[0], always_approve=sticky)

        issuing = True

        async def decide(*args: Any) -> bool:
            if late and not issuing:
                answer()
            return True

        east = a.as_tool("delegate", "east", needs_approval=decide, failure_error_function=None)
        west = b.as_tool(
            "delegate", "west", needs_approval=decide, is_enabled=False, failure_error_function=None
        )
        root: Agent[Any] = Agent(
            name="root",
            tools=[east, west, b.as_tool("other", "west", is_enabled=False)],
            tool_use_behavior="stop_on_first_tool",
            model=ScriptedModel(
                [
                    [get_function_tool_call("delegate", '{"input":"go"}', call_id=i)]
                    for i in ("same", "next" if sticky else "same")
                ]
            ),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        first = await Runner.run(root, "start", run_config=cfg)
        issuing = False
        if not late:
            answer()
        root.tools = [west if change else east]
        west.is_enabled = True
        second = await Runner.run(root, "new", context=first.context_wrapper, run_config=cfg)
        if not change and sticky:
            assert calls == ["east"]
            assert not second.interruptions
        else:
            assert not calls
            assert len(second.interruptions) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("save", [False, True])
    @pytest.mark.parametrize("revert", [False, True])
    async def test_first_invoker_is_captured_after_discovery(
        self, save: bool, revert: bool
    ) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=True)
        def act() -> str:
            calls.append("original")
            return "bad"

        @function_tool(needs_approval=True, name_override="act")
        def alternate() -> str:
            calls.append("actual")
            return "ok"

        original = act.on_invoke_tool

        def choose(*_: Any) -> bool:
            act.on_invoke_tool = alternate.on_invoke_tool
            return True

        act.is_enabled = choose
        a, b = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None)],
                tools=[act],
                model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="work")]]),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[handoff(a, tool_name_override="east"), handoff(b, tool_name_override="west")],
            model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="go")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        act.is_enabled = True
        if revert:
            act.on_invoke_tool = original
            with pytest.raises(UserError, match="different local tool handler"):
                if save:
                    state.to_string()
                else:
                    await Runner.run(root, state, run_config=cfg)
            assert not calls
        else:
            if save:
                state = await RunState.from_string(root, state.to_string())
            await Runner.run(root, state, run_config=cfg)
            assert calls == ["actual"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("save", [False, True])
    async def test_partial_nested_decisions_keep_parent_approval(self, save: bool) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=True)
        def wait() -> str:
            calls.append("wait")
            return "done"

        child: Agent[Any] = Agent(
            name="child",
            tools=[wait],
            model=ScriptedModel(
                [[get_function_tool_call("wait", "{}", call_id=k) for k in ("one", "two")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        a, b = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None)],
                tools=[
                    child.as_tool(
                        "delegate", "work", needs_approval=True, failure_error_function=None
                    )
                ],
                model=ScriptedModel(
                    [[get_function_tool_call("delegate", '{"input":"go"}', call_id="work")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[handoff(a, tool_name_override="east"), handoff(b, tool_name_override="west")],
            model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="go")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        result = await Runner.run(root, "go", run_config=cfg)
        for k, names in enumerate([["delegate"], ["wait", "wait"], ["wait"]]):
            assert [i.tool_name for i in result.interruptions] == names
            state = result.to_state()
            state.approve(state.get_interruptions()[0])
            if save and k == 2:
                state = await RunState.from_string(root, state.to_string())
            result = await Runner.run(root, state, run_config=cfg)
        assert not result.interruptions
        assert calls == ["wait", "wait"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["override", "deserializer"])
    @pytest.mark.parametrize("cancel", [False, True])
    async def test_failed_restore_does_not_publish_saved_decisions(
        self, source: str, cancel: bool
    ) -> None:
        entered = asyncio.Event()
        restoring = False

        async def enabled(*_: Any) -> bool:
            if restoring and cancel:
                entered.set()
                await asyncio.Event().wait()
            return not restoring

        a, b = [
            SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks(),
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_text_message(label)]]),
            )
            for label in ["A", "B"]
        ]
        left = a.as_tool("delegate", "work", needs_approval=True, is_enabled=enabled)
        right = b.as_tool("delegate", "work", needs_approval=True, is_enabled=False)
        root = Agent[Any](
            name="root",
            tools=[left, right, b.as_tool("extra", "B", is_enabled=False)],
            model=ScriptedModel(
                [
                    [get_function_tool_call("delegate", '{"input":"go"}', call_id="id")]
                    for _ in range(2)
                ]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg, context={})).to_state()
        state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        wrapper: RunContextWrapper[Any] = RunContextWrapper(context={})
        original = wrapper.usage
        restoring = True
        right.is_enabled = True

        async def restore() -> None:
            if source == "override":
                await RunState.from_string(root, saved, context_override=wrapper)
            else:
                await RunState.from_string(root, saved, context_deserializer=lambda _: wrapper)

        if cancel:
            task = asyncio.create_task(restore())
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(UserError, match="original SDK|different agent tool target"):
                await restore()
        root.tools = [right]
        assert wrapper.usage is original
        fresh = await Runner.run(root, "fresh", context=wrapper, run_config=cfg)
        assert [i.tool_name for i in fresh.interruptions] == ["delegate"]
        assert isinstance(b.model, ScriptedModel)
        assert not b.model.calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["fail", "cancel", "shared", "separate"])
    async def test_caller_wrappers_are_updated_only_after_all_children_restore(
        self, mode: str
    ) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=True)
        def act() -> str:
            calls.append("act")
            return "ok"

        @function_tool(name_override="act", needs_approval=True)
        def other() -> str:
            return "other"

        sides = ("east", "west")
        east, west = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None)],
                tools=[act],
                model=ScriptedModel(
                    [[get_function_tool_call("act", "{}", call_id=k)] for k in (side, "fresh")]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            for side in sides
        ]
        root = Agent[Any](
            name="parent",
            tools=[east.as_tool("east", "work"), west.as_tool("west", "work")],
            model=ScriptedModel(
                [
                    [
                        get_function_tool_call(side, '{"input":"go"}', call_id="to-" + side)
                        for side in sides
                    ]
                ]
            ),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", context={}, run_config=cfg)).to_state()
        for item in state.get_interruptions():
            state.approve(item, always_approve=True)
        saved = state.to_string()
        wrappers: list[RunContextWrapper[Any]] = []

        def restore(data: Mapping[str, Any]) -> RunContextWrapper[Any]:
            if mode == "shared" and wrappers:
                return wrappers[0]
            wrappers.append(RunContextWrapper(context=dict(data)))
            return wrappers[-1]

        reached = asyncio.Event()

        async def suspend(*_: Any) -> bool:
            reached.set()
            await asyncio.Event().wait()
            return True

        if mode == "cancel":
            west.tools = [replace(act, is_enabled=suspend)]
            task = asyncio.create_task(
                RunState.from_string(root, saved, context_deserializer=restore)
            )
            await asyncio.wait_for(reached.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif mode == "fail":
            west.tools = [other]
            with pytest.raises(UserError):
                await RunState.from_string(root, saved, context_deserializer=restore)
        else:
            restored = await RunState.from_string(root, saved, context_deserializer=restore)
            assert restored._context is wrappers[0]
            if mode == "separate":
                assert wrappers[1].is_tool_approved("act", "east") is True
                return

        fresh = await Runner.run(
            east, "another", run_config=cfg, context=wrappers[0 if mode == "shared" else 1]
        )
        assert [i.tool_name for i in fresh.interruptions] == ["act"]
        assert not calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize("concurrent", [True, False])
    async def test_restore_rechecks_completed_invocations_and_usage(self, concurrent: bool) -> None:
        from agents.usage import Usage

        @function_tool
        def prepare() -> str:
            return "ok"

        @function_tool(needs_approval=True)
        def act() -> str:
            return "done"

        entered, release = asyncio.Event(), asyncio.Event()

        async def choose(*_: Any) -> bool:
            entered.set()
            await release.wait()
            return True

        a, b = [
            SandboxAgent[Any](name="worker", capabilities=[Memory(read=None)]) for _ in range(2)
        ]
        root = Agent[Any](
            name="root",
            tools=[a.as_tool("east", "east"), b.as_tool("west", "west"), act],
            model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="call")]]),
        )
        cfg = RunConfig(tracing_disabled=True)
        saved = (await Runner.run(root, "go", run_config=cfg)).to_state().to_string()
        prior = Agent[Any](
            name="prior",
            tools=[prepare],
            model=ScriptedModel([[get_function_tool_call("prepare", "{}", call_id="prior")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        supplied = (await Runner.run(prior, "first", context={}, run_config=cfg)).context_wrapper
        act.is_enabled = choose
        task = asyncio.create_task(RunState.from_string(root, saved, context_override=supplied))
        await asyncio.wait_for(entered.wait(), 3)
        if concurrent:
            standalone = Agent[Any](
                name="standalone",
                model=ScriptedModel(
                    [[get_text_message("ok")]], default_usage=Usage(requests=1, total_tokens=123)
                ),
            )
            result = await Runner.run(standalone, "independent", context=supplied, run_config=cfg)
            tokens = result.context_wrapper.usage.total_tokens
            release.set()
            with pytest.raises(UserError, match="Caller context changed"):
                await task
            assert result.context_wrapper.usage.total_tokens == tokens
            assert result.to_state().to_json()["context"]["usage"]["total_tokens"] == tokens
        else:
            release.set()
            assert (await task)._context is supplied

    @pytest.mark.asyncio
    @pytest.mark.parametrize("changed", [False, True])
    @pytest.mark.parametrize("converted", [False, True])
    async def test_discovery_cannot_transfer_an_unvalidated_grant(
        self, changed: bool, converted: bool
    ) -> None:
        from pydantic import TypeAdapter

        contexts: list[RunContextWrapper[Any]] = []
        active = "a"
        adapter = TypeAdapter(RunContextWrapper[Any])

        def enabled(ctx: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
            contexts.append(adapter.validate_json(adapter.dump_json(ctx)) if converted else ctx)
            return active == "a"

        a, b = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_text_message(s)]]),
            )
            for s in ["a", "b"]
        ]
        left = a.as_tool("work", "work", needs_approval=True, is_enabled=enabled)
        right = b.as_tool("work", "work", needs_approval=True, is_enabled=lambda *_: active == "b")
        parent = Agent[Any](
            name="parent",
            tools=[left, right, b.as_tool("extra", "work", is_enabled=False)],
            model=ScriptedModel(
                [
                    [get_function_tool_call("work", '{"input":"go"}', call_id="work")]
                    for _ in range(2)
                ]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(parent, "start", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        contexts.clear()
        if changed:
            active = "b"
            with pytest.raises(UserError):
                await RunState.from_string(parent, saved)
        else:
            restored = await RunState.from_string(parent, saved)
            assert restored._context is not None
            assert restored._context.is_tool_approved("work", "work") is True

        active = "b"
        parent.tools = [right]
        fresh = await Runner.run(parent, "new", context=contexts[0], run_config=cfg)
        assert [i.tool_name for i in fresh.interruptions] == ["work"]
        assert isinstance(b.model, ScriptedModel)
        assert not b.model.calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "sticky, query, reject_first",
        [
            (False, "u", False),
            (True, "u", False),
            (True, "u2", False),
            (True, "future", False),
            (True, "u2", True),
            (True, "future", True),
        ],
    )
    async def test_completed_approval_can_enable_pending_delegate(
        self, sticky: bool, query: str, reject_first: bool
    ) -> None:
        from pydantic import TypeAdapter

        observed: list[RunContextWrapper[Any]] = []

        @function_tool(needs_approval=True)
        def unlock() -> str:
            return "ok"

        def unlocked(context: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
            observed.append(context)
            return context.is_tool_approved("unlock", query) is True

        east, west = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_text_message(label)]]),
            )
            for label in ("east", "west")
        ]
        root = Agent[Any](
            name="parent",
            tools=[
                unlock,
                east.as_tool("east", "east", is_enabled=unlocked, needs_approval=True),
                west.as_tool("west", "west"),
            ],
            model=ScriptedModel(
                [
                    [get_function_tool_call("unlock", "{}", call_id="u")],
                    *(
                        [[get_function_tool_call("unlock", "{}", call_id="u2")]]
                        if query == "u2"
                        else []
                    ),
                    [get_function_tool_call("east", '{"input":"go"}', call_id="d")],
                    [get_text_message("done")],
                ]
            ),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "start", run_config=cfg)).to_state()
        first = state.get_interruptions()[0]
        state.approve(first, always_approve=sticky)
        if reject_first:
            state.reject(first)
        state = (await Runner.run(root, state, run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        observed.clear()
        restored = await RunState.from_string(root, state.to_string())
        adapter = TypeAdapter(RunContextWrapper[Any])
        assert observed
        for wrapper in observed:
            if reject_first:
                assert wrapper.is_tool_approved("unlock", "u") is False
            assert wrapper.is_tool_approved("unlock", "future") is None
            copied = adapter.validate_json(adapter.dump_json(wrapper))
            assert copied.is_tool_approved("unlock", "future") is None
        result = await Runner.run(root, restored, run_config=cfg)
        assert result.final_output == "done"
        assert isinstance(east.model, ScriptedModel)
        assert len(east.model.calls) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("convert", [False, True])
    async def test_disabled_new_peer_does_not_inherit_inactive_gateway_default(
        self, convert: bool
    ) -> None:
        from pydantic import TypeAdapter

        @function_tool(needs_approval=True)
        def pause() -> str:
            return "ok"

        @function_tool(needs_approval=True, is_enabled=False)
        def work(input: str) -> str:
            return "unexpected"

        a, b = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_text_message(label)]]),
            )
            for label in ("a", "b")
        ]
        waiting = Agent[Any](
            name="waiting",
            tools=[pause],
            model=ScriptedModel([[get_function_tool_call("pause", "{}", call_id="pause")]]),
            tool_use_behavior="stop_on_first_tool",
        )

        def gateway(delegate: FunctionTool) -> Agent[Any]:
            return Agent[Any](
                name="parent",
                hooks=AgentHooks(),
                tools=[delegate],
                handoffs=[waiting],
                model=ScriptedModel(
                    [
                        [get_function_tool_call("work", '{"input":"go"}', call_id="first")],
                        [get_handoff_tool_call(waiting, call_id="next")],
                        [get_function_tool_call("work", '{"input":"go"}', call_id="later")],
                        [get_text_message("end")],
                    ]
                ),
            )

        original = a.as_tool("work", "work", needs_approval=True)
        east, west = gateway(original), gateway(b.as_tool("work", "work", needs_approval=True))
        root = Agent[Any](
            name="root",
            handoffs=[
                handoff(east, tool_name_override="east"),
                handoff(west, tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(east, "east", call_id="go")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "start", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=True)
        saved = (await Runner.run(root, state, run_config=cfg)).to_state().to_string()
        east.tools.append(work)
        restored = await RunState.from_string(root, saved)
        restored.approve(restored.get_interruptions()[0])
        wrapper = (await Runner.run(root, restored, run_config=cfg)).context_wrapper
        if convert:
            adapter = TypeAdapter(RunContextWrapper[Any])
            wrapper = adapter.validate_json(adapter.dump_json(wrapper))
        original.is_enabled = False
        work.is_enabled = True
        fresh = await Runner.run(east, "fresh", run_config=cfg, context=wrapper)
        assert [i.tool_name for i in fresh.interruptions] == ["work"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mode",
        [
            "original",
            "same_invoker",
            "rebuilt",
            "distinct",
            "late",
            "late_template",
            "late_alias",
            "declared",
            "declared_live",
        ],
    )
    @pytest.mark.parametrize("selection", ["unchanged", "stale", "switch"])
    @pytest.mark.parametrize("sticky", [True, False])
    async def test_reenabled_copy_must_keep_the_discovered_callback(
        self, mode: str, selection: str, sticky: bool
    ) -> None:
        calls: list[str] = []
        enabled = True

        switched = False
        approved: FunctionTool | None = None

        def build() -> tuple[Agent[Any], Agent[Any], FunctionTool]:
            def make(label: str) -> FunctionTool:
                @function_tool(needs_approval=True)
                def act() -> str:
                    calls.append(label)
                    return label

                return act

            nonlocal approved

            @function_tool(name_override="act", needs_approval=True)
            def distinct() -> str:
                calls.append("selected")
                return "selected"

            act, alternate = make("old"), make("apply")
            if mode != "same_invoker" or approved is None:
                approved = distinct if mode == "distinct" else make("selected")
            selected = approved

            def choose(context: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
                if mode.startswith("late") and not enabled:
                    return False
                current = agent.tools[0]
                assert isinstance(current, FunctionTool)
                current.on_invoke_tool = (alternate if switched else selected).on_invoke_tool
                return enabled

            if mode.startswith("late"):
                selected = distinct
            if mode.startswith("declared"):
                act = selected

            @function_tool(name_override="act", needs_approval=True, is_enabled=False)
            def inactive() -> str:
                calls.append("inactive")
                return "inactive"

            act.is_enabled = choose
            left, right = [
                Agent[Any](
                    name="gateway",
                    tools=[act, inactive] if mode == "late_alias" else [act],
                    handoffs=[SandboxAgent(name="worker", capabilities=[Memory(read=None)])],
                    model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="c")]]),
                    tool_use_behavior="stop_on_first_tool",
                )
                for _ in range(2)
            ]
            root = Agent[Any](
                name="root",
                handoffs=[
                    handoff(left, tool_name_override="left"),
                    handoff(right, tool_name_override="right"),
                ],
                model=ScriptedModel([[get_handoff_tool_call(left, "left", call_id="go")]]),
            )
            return root, left, act

        cfg = RunConfig(tracing_disabled=True)
        root, left, act = build()
        before = replace(act, is_enabled=True)
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=sticky)
        saved = state.to_string()
        if mode not in ("original", "late_template", "late_alias", "declared_live"):
            root, left, act = build()
            before = replace(act, is_enabled=True)
        if mode in ("late_template", "late_alias"):
            left.tools[0] = replace(before, is_enabled=act.is_enabled)
        switched = selection == "switch"
        enabled = False
        loaded = await RunState.from_string(root, saved)
        enabled = True
        if selection == "stale":
            left.tools[0] = before
        elif mode.startswith("late"):
            left.tools[0] = replace(before, is_enabled=act.is_enabled)
        else:
            left.tools[0] = replace(act, is_enabled=True)
        if mode == "late_alias" and selection != "unchanged":
            # Neither alias has the originally approved name. A new
            # approval is safe because no prior grant was transferred.
            result = await Runner.run(root, loaded, run_config=cfg)
            assert [i.tool_name for i in result.interruptions] == ["act"]
            assert calls == []
        elif (
            selection == "switch"
            or (selection == "stale" and not mode.startswith("declared"))
            or mode == "rebuilt"
        ):
            with pytest.raises(UserError, match="different local tool handler"):
                await Runner.run(root, loaded, run_config=cfg)
            assert calls == []
        else:
            result = await Runner.run(root, loaded, run_config=cfg)
            assert result.final_output == "selected"
            assert calls == ["selected"]

    @pytest.mark.asyncio
    async def test_discovery_reads_saved_worker_decision_before_reissuing_live_request(
        self,
    ) -> None:
        previous: ToolApprovalItem | None = None
        decisions: list[bool | None] = []

        def enabled(ctx: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
            if previous is None:
                return True
            decisions.append(ctx.get_approval_status("east", "e", existing_pending=previous))
            return decisions[-1] is True

        east, west = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_text_message(name)]]),
            )
            for name in ("east", "west")
        ]
        root = Agent[Any](
            name="root",
            tools=[
                east.as_tool("east", "east", needs_approval=True),
                west.as_tool("west", "west", needs_approval=True, is_enabled=enabled),
            ],
            model=ScriptedModel(
                [
                    [
                        get_function_tool_call(name, '{"input":"go"}', call_id=name[0])
                        for name in ("east", "west")
                    ],
                    [get_text_message("done")],
                ]
            ),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        first, second = state.get_interruptions()
        state.approve(first)
        state.approve(second)
        saved = state.to_string()
        previous = first
        loaded = await RunState.from_string(root, saved)
        assert decisions == [True]
        # Live inventories also inspect the original interruption after restore.
        assert (await Runner.run(root, loaded, run_config=cfg)).final_output == "done"
        assert len(decisions) > 1 and all(decisions)

    @pytest.mark.asyncio
    async def test_reenabled_copy_retains_the_approved_callback(self) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=True)
        def act() -> str:
            calls.append("act")
            return "ok"

        @function_tool(name_override="act", is_enabled=False, needs_approval=True)
        def alias() -> str:
            raise AssertionError

        left, right = [
            Agent[Any](
                name="gateway",
                handoffs=[SandboxAgent(name="worker", capabilities=[Memory(read=None)])],
                tools=[act, alias],
                model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="c")]]),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        root = Agent[Any](
            name="root",
            handoffs=[
                handoff(left, tool_name_override="left"),
                handoff(right, tool_name_override="right"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(left, "left", call_id="go")]]),
        )
        config = RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "go", run_config=config)).to_state()
        state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        act.is_enabled = False
        loaded = await RunState.from_string(root, saved)
        left.tools[0] = replace(act, is_enabled=True)
        result = await Runner.run(root, loaded, run_config=config)
        assert result.final_output == "ok"
        assert calls == ["act"]

    @pytest.mark.asyncio
    async def test_discovery_can_inspect_pending_sibling_without_granting_nested_run(self) -> None:
        pending: ToolApprovalItem | None = None
        nested: list[str] = []
        executed: list[str] = []

        @function_tool(needs_approval=True)
        def unlock() -> str:
            executed.append("unlock")
            return "ok"

        async def enabled(ctx: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
            if pending is None or nested:
                return True
            if ctx.get_approval_status("unlock", "u", existing_pending=pending) is not True:
                return False
            nested.append("checking")
            inner = await Runner.run(agent, "nested", context=ctx, run_config=cfg)
            nested.extend(str(item.tool_name) for item in inner.interruptions)
            return True

        east, west = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_text_message(label)]]),
            )
            for label in ("east", "west")
        ]
        parent = Agent[Any](
            name="root",
            tools=[
                unlock,
                east.as_tool("east", "east", is_enabled=enabled, needs_approval=True),
                west.as_tool("west", "west"),
            ],
            model=ScriptedModel(
                [
                    [
                        get_function_tool_call("unlock", "{}", call_id="u"),
                        get_function_tool_call("east", '{"input":"go"}', call_id="d"),
                    ],
                    [get_function_tool_call("unlock", "{}", call_id="nested")],
                    [get_text_message("done")],
                ]
            ),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(parent, "go", run_config=cfg)).to_state()
        pending = state.get_interruptions()[0]
        state.approve(pending, always_approve=True)
        state.approve(state.get_interruptions()[1])
        loaded = await RunState.from_string(parent, state.to_string())
        assert nested == ["checking", "unlock"]
        assert executed == []
        assert (await Runner.run(parent, loaded, run_config=cfg)).final_output == "done"
        assert executed == ["unlock"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["exact", "standing", "denied_default", "reject"])
    async def test_discovery_can_inspect_pending_grant_without_exporting_it(
        self, mode: str
    ) -> None:
        from pydantic import TypeAdapter

        adapter = TypeAdapter(RunContextWrapper[Any])
        captured: list[RunContextWrapper[Any]] = []
        inspect = False

        def enabled(ctx: RunContextWrapper[Any], owner: Agent[Any]) -> bool:
            if not ctx.context.get("pending"):
                return True
            if inspect:
                captured.extend([ctx, adapter.validate_json(adapter.dump_json(ctx))])
            return (
                ctx.is_tool_approved("east", "d") is True
                and ctx.get_rejection_message("east", "d") is None
            )

        east, west = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_text_message(label)]]),
            )
            for label in ("east", "west")
        ]
        root = Agent[Any](
            name="parent",
            tools=[
                east.as_tool("east", "east", is_enabled=enabled, needs_approval=True),
                west.as_tool("west", "west"),
            ],
            model=ScriptedModel(
                [
                    [get_function_tool_call("east", '{"input":"go"}', call_id="d")],
                    [get_text_message("done")],
                ]
            ),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        paused = await Runner.run(root, "go", context={}, run_config=cfg)
        paused.context_wrapper.context["pending"] = True
        state = paused.to_state()
        request = state.get_interruptions()[0]
        if mode == "denied_default":
            state.reject(request, always_reject=True, rejection_message="default denied")
        if mode == "reject":
            state.reject(request, rejection_message="denied by owner")
        else:
            state.approve(request, always_approve=mode == "standing")
        inspect = True
        restored = await RunState.from_string(root, state.to_string())
        inspect = False
        assert captured
        assert all(wrapper.is_tool_approved("east", "d") is not True for wrapper in captured)
        result = await Runner.run(root, restored, run_config=cfg)
        assert result.final_output == "done"
        if mode == "reject":
            assert "denied by owner" in str(result.to_input_list())
            assert isinstance(east.model, ScriptedModel) and not east.model.calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize("shell", [False, True])
    @pytest.mark.parametrize("reverse", [False, True])
    async def test_session_denial_enabling_a_delegate(self, shell: bool, reverse: bool) -> None:
        from agents.sandbox.capabilities import Shell

        calls: list[str] = []
        key = "exec_command" if shell else "work"
        switched = False

        def alternate(ctx: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
            return switched or ctx.is_tool_approved(key, "call") is False

        def original(ctx: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
            return not alternate(ctx, agent)

        @function_tool(needs_approval=True, is_enabled=original)
        def work(input: str) -> str:
            calls.append(input)
            return "ok"

        class Extra(Capability):
            type: str = "extra"

            def tools(self) -> list[Tool]:
                return [work]

        def configure(tools: Any) -> None:
            tools.exec_command.needs_approval = True
            tools.exec_command.is_enabled = original

        model = ScriptedModel()
        child = Agent[Any](name="child", model=model)
        east, west = [
            SandboxAgent[Any](
                name="worker",
                instructions=side,
                tools=[child.as_tool(key, key, is_enabled=alternate, needs_approval=True)],
                capabilities=[
                    Memory(read=None),
                    Shell(configure_tools=configure) if shell else Extra(),
                ],
                model=ScriptedModel(
                    [
                        [
                            get_function_tool_call(
                                key, '{"cmd":"pwd"}' if shell else '{"input":"go"}', call_id="call"
                            )
                        ],
                        [get_text_message("done")],
                    ]
                ),
            )
            for side in ("east", "west")
        ]
        root = Agent[Any](
            name="root",
            handoffs=[
                handoff(east, tool_name_override="east"),
                handoff(west, tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(east, "east", call_id="go")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.reject(state.get_interruptions()[0], rejection_message="denied by owner")
        for _ in range(2):
            state = await RunState.from_string(root, state.to_string())
        if reverse:
            switched = True
            state.approve(state.get_interruptions()[0])
            with pytest.raises(UserError, match="different (agent tool target|local tool handler)"):
                await Runner.run(root, state, run_config=cfg)
        else:
            result = await Runner.run(root, state, run_config=cfg)
            assert result.final_output == "done"
            assert "denied by owner" in str(result.to_input_list())
        assert not calls and not model.calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize("namespace", [None, "accounts"])
    @pytest.mark.parametrize("changed", [False, True])
    @pytest.mark.parametrize("sticky", [False, True])
    @pytest.mark.parametrize(
        "declaration",
        [
            "same",
            "copy",
            "rebuilt",
            "inverse",
            "disabled",
            "error",
            "selected-copy",
            "template-copy",
            "template-retry",
            "retry-copy",
            "rebuilt-retry",
        ],
    )
    @pytest.mark.parametrize("kind", ["partial", "closure", "plain"])
    async def test_restore_same_registration_after_discovery(
        self, namespace: str | None, changed: bool, sticky: bool, declaration: str, kind: str
    ) -> None:
        calls: list[str] = []

        async def service(ctx: RunContextWrapper[Any], args: str, *, mode: str = "preview") -> str:
            calls.append(mode)
            return mode

        def make_tool(label: str) -> FunctionTool:
            @function_tool(name_override="act", needs_approval=True)
            def act() -> str:
                calls.append(label)
                return label

            return act

        if kind == "closure":
            preview = make_tool("preview").on_invoke_tool
            apply = make_tool("apply").on_invoke_tool
        else:
            preview = service if kind == "plain" else partial(service, mode="preview")
            apply = partial(service, mode="apply")

        initial = (
            make_tool("default").on_invoke_tool if declaration.startswith("template") else preview
        )

        def declare() -> FunctionTool:
            registration = FunctionTool(
                name="act",
                description="Act",
                params_json_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                needs_approval=True,
                on_invoke_tool=apply if declaration in ("inverse", "selected-copy") else initial,
            )
            if namespace:
                [registration] = tool_namespace(
                    name=namespace, description="account", tools=[registration]
                )
            return registration

        registration = declare()
        template = replace(registration)
        active = preview
        first_failure = False

        def choose(ctx: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
            registration.on_invoke_tool = active
            if first_failure and declaration in (
                "error",
                "template-retry",
                "retry-copy",
                "rebuilt-retry",
            ):
                raise RuntimeError("predicate failed")
            return not first_failure

        registration.is_enabled = choose
        gates = [
            Agent[Any](
                name="gateway",
                hooks=AgentHooks(),
                tools=[registration],
                handoffs=[SandboxAgent[Any](name="worker", capabilities=[Memory(read=None)])],
                model=ScriptedModel(
                    [[get_function_tool_call("act", "{}", call_id="action", namespace=namespace)]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        root = Agent[Any](
            name="parent",
            handoffs=[
                handoff(gates[0], tool_name_override="left"),
                handoff(gates[1], tool_name_override="right"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(gates[0], "left", call_id="go")]]),
        )
        cfg = RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=sticky)
        saved = state.to_string()
        if declaration in ("retry-copy", "rebuilt-retry"):
            gates[0] = gates[0].clone()
            root.handoffs[0] = handoff(gates[0], tool_name_override="left")
        if declaration != "same":
            registration = (
                replace(registration) if declaration in ("copy", "selected-copy") else declare()
            )
            if declaration.startswith("template"):
                registration = replace(template)
            if declaration == "rebuilt-retry":

                def rebuilt_selector(ctx: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
                    return choose(ctx, agent)

                registration.is_enabled = rebuilt_selector
            else:
                registration.is_enabled = choose
            for gate in gates:
                gate.tools = [registration]
        root.handoffs.reverse()
        if changed:
            active = apply
            if declaration in (
                "disabled",
                "error",
                "template-retry",
                "retry-copy",
                "rebuilt-retry",
            ):
                first_failure = True
                if declaration == "disabled":
                    restored = await RunState.from_string(root, saved)
                    assert restored.get_interruptions()
                else:
                    with pytest.raises(RuntimeError):
                        await RunState.from_string(root, saved)
                assert not calls
                first_failure = False
                if declaration in ("retry-copy", "rebuilt-retry"):
                    registration = replace(registration)
                    for gate in gates:
                        gate.tools = [registration]
            for _ in range(2):
                with pytest.raises(UserError, match="different local tool handler"):
                    await RunState.from_string(root, saved)
            assert not calls
            active = preview
        loaded = await RunState.from_string(root, saved)
        await Runner.run(root, loaded, run_config=cfg)
        assert calls == ["preview"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("resave", [False, True])
    @pytest.mark.parametrize("sticky", [False, True])
    @pytest.mark.parametrize("mode", ["edit", "replace", "resume"])
    async def test_rebuilt_selector_cannot_reassign_approval_after_failed_lookup(
        self, resave: bool, sticky: bool, mode: str
    ) -> None:
        import gc
        import weakref

        calls: list[str] = []
        phase = "run"

        class Resource:
            pass

        def build() -> tuple[Agent[Any], Agent[Any], weakref.ReferenceType[Resource]]:
            def make(label: str) -> tuple[FunctionTool, weakref.ReferenceType[Resource]]:
                resource = Resource()

                @function_tool(needs_approval=True)
                def act() -> str:
                    assert resource is not None
                    calls.append(label)
                    return label

                return act, weakref.ref(resource)

            preview, original = make("preview")
            apply, _ = make("apply")

            def select(_: RunContextWrapper[Any], owner: Agent[Any]) -> bool:
                if phase in ("fail", "retry"):
                    tool = owner.tools[0]
                    assert isinstance(tool, FunctionTool)
                    if mode == "replace":
                        owner.tools[0] = replace(tool, on_invoke_tool=apply.on_invoke_tool)
                    else:
                        tool.on_invoke_tool = apply.on_invoke_tool
                if phase == "fail":
                    raise RuntimeError("failed discovery")
                return phase != "disabled"

            preview.is_enabled = select
            left, right = [
                Agent[Any](
                    name="gateway",
                    tools=[preview],
                    handoffs=[SandboxAgent(name="worker", capabilities=[Memory(read=None)])],
                    model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="action")]]),
                    tool_use_behavior="stop_on_first_tool",
                )
                for _ in range(2)
            ]
            root = Agent[Any](
                name="root",
                handoffs=[
                    handoff(left, tool_name_override="left"),
                    handoff(right, tool_name_override="right"),
                ],
                model=ScriptedModel([[get_handoff_tool_call(left, "left", call_id="go")]]),
            )
            return root, left, original

        cfg = RunConfig(tracing_disabled=True)
        root, _, _ = build()
        state = (await Runner.run(root, "start", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=sticky)
        saved = state.to_string()
        if resave:
            phase = "disabled"
            saved = (await RunState.from_string(root, saved)).to_string()
            assert not json.loads(saved)["last_processed_response"]["functions"]
        root, left, original = build()
        if mode == "resume":
            phase = "load"
            loaded = await RunState.from_string(root, saved)
            phase = "fail"
            with pytest.raises(RuntimeError):
                await Runner.run(root, loaded, run_config=cfg)
        else:
            phase = "fail"
            with pytest.raises(RuntimeError):
                await RunState.from_string(root, saved)
            if mode == "edit":
                await asyncio.sleep(0)
                gc.collect()
                assert original() is None
        if not resave:
            tool = left.tools[0]
            assert isinstance(tool, FunctionTool)
            left = left.clone(tools=[replace(tool)])
            root.handoffs[0] = handoff(left, tool_name_override="left")
        phase = "retry"
        with pytest.raises(UserError, match="different local tool handler"):
            restored = await RunState.from_string(root, saved)
            await Runner.run(root, restored, run_config=cfg)
        assert calls == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancel", [False, True])
    async def test_failed_discovery_cannot_reassign_completed_standing_grant(
        self, cancel: bool
    ) -> None:
        calls: list[str] = []
        fail = False

        def build(initial: bool) -> tuple[Agent[Any], Agent[Any]]:
            def make(label: str) -> FunctionTool:
                @function_tool(needs_approval=True)
                def act() -> str:
                    calls.append(label)
                    return label

                return act

            @function_tool(needs_approval=True)
            def pause() -> str:
                return "ok"

            def worker() -> Agent[Any]:
                preview, apply = make("preview"), make("apply")

                def enabled(_: RunContextWrapper[Any], owner: Agent[Any]) -> bool:
                    if fail:
                        preview.on_invoke_tool = apply.on_invoke_tool
                        if cancel:
                            raise asyncio.CancelledError
                        return False
                    return True

                preview.is_enabled = enabled
                steps = [
                    [get_function_tool_call("act", "{}", call_id="a")],
                    [get_function_tool_call("pause", "{}", call_id="p")],
                    [get_function_tool_call("act", "{}", call_id="b")],
                ]
                return Agent[Any](
                    name="gateway",
                    tools=[preview, pause],
                    handoffs=[SandboxAgent(name="worker", capabilities=[Memory(read=None)])],
                    model=ScriptedModel(steps if initial else steps[2:]),
                )

            left, right = worker(), worker()
            root = Agent[Any](
                name="root",
                handoffs=[
                    handoff(left, tool_name_override="left"),
                    handoff(right, tool_name_override="right"),
                ],
                model=ScriptedModel([[get_handoff_tool_call(left, "left", call_id="go")]]),
            )
            return root, left

        cfg = RunConfig(tracing_disabled=True)
        root, _ = build(True)
        state = (await Runner.run(root, "start", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=True)
        state = (await Runner.run(root, state, run_config=cfg)).to_state()
        assert calls == ["preview"]
        state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        root, left = build(False)
        fail = True
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await RunState.from_string(root, saved)
        else:
            await RunState.from_string(root, saved)
        fail = False
        left = left.clone(tools=[replace(t) for t in left.tools if isinstance(t, FunctionTool)])
        root.handoffs[0] = handoff(left, tool_name_override="left")
        loaded = await RunState.from_string(root, saved)
        result = await Runner.run(root, loaded, run_config=cfg)
        assert [item.tool_name for item in result.interruptions] == ["act"]
        assert calls == ["preview"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("slotted", [False, True])
    @pytest.mark.parametrize("interrupt", [False, True])
    async def test_retired_nested_handler_can_be_collected(
        self, slotted: bool, interrupt: bool
    ) -> None:
        import gc
        import weakref

        class Resource:
            pass

        class Handler:
            __slots__ = ("resource",)

            def __init__(self, resource: Resource) -> None:
                self.resource = resource

            async def __call__(self, ctx: Any, args: str) -> str:
                return str(self.resource)

        async def replacement(ctx: Any, args: str) -> str:
            return "new"

        tool = FunctionTool(
            name="act",
            description="act",
            params_json_schema={},
            on_invoke_tool=replacement,
            needs_approval=interrupt,
        )

        async def run() -> weakref.ReferenceType[Resource]:
            resource = Resource()

            async def handle(ctx: Any, args: str) -> str:
                return str(resource)

            tool.on_invoke_tool = Handler(resource) if slotted else handle
            worker = Agent[Any](
                name="child",
                model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="a")]]),
                tools=[tool],
                tool_use_behavior="stop_on_first_tool",
            )
            root = Agent[Any](
                name="root",
                tools=[worker.as_tool("enter", "go", failure_error_function=None)],
                model=ScriptedModel(
                    [[get_function_tool_call("enter", '{"input":"go"}', call_id="e")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            result = await Runner.run(root, "input", run_config=RunConfig(tracing_disabled=True))
            assert bool(result.interruptions) == interrupt
            if interrupt:
                assert result.to_state().to_string()
            return weakref.ref(resource)

        retired = await run()
        tool.on_invoke_tool = replacement
        await asyncio.sleep(0)
        gc.collect()
        assert retired() is None

    def test_slotted_public_callback_copy_needs_original_live_witness(self) -> None:
        import gc

        from agents.run_state import _matches_public_handler, _public_handler_source

        class Handler:
            __slots__ = ()

            async def __call__(self, context: Any, arguments: str) -> str:
                return "ok"

        tool = FunctionTool(
            name="act", description="Act", params_json_schema={}, on_invoke_tool=Handler()
        )
        source = _public_handler_source(tool)
        copy = replace(tool)
        assert _matches_public_handler(copy, source)
        assert not _matches_public_handler(replace(tool, on_invoke_tool=Handler()), source)
        del tool
        gc.collect()
        assert not _matches_public_handler(copy, source)

    def test_public_invoker_lifetime_tracks_callback_across_registrations(self) -> None:
        import gc

        from agents.run_state import _live_public_invokers, _public_handler_source

        async def service(ctx: RunContextWrapper[Any], args: str, *, mode: str) -> str:
            return mode

        def declare(callback: partial[Any]) -> str:
            tool = FunctionTool(
                name="act", description="Act", params_json_schema={}, on_invoke_tool=callback
            )
            return _public_handler_source(tool)

        callback = partial(service, mode="preview")
        key = id(callback)
        sources = [declare(callback).split(":") for _ in range(20)]
        assert len({source[2] for source in sources}) == 20
        assert len({source[3] for source in sources}) == 1
        assert declare(partial(service, mode="apply")).split(":")[3] != sources[0][3]
        assert key in _live_public_invokers
        del callback
        gc.collect()
        assert key not in _live_public_invokers

    @pytest.mark.asyncio
    @pytest.mark.parametrize("delegate", [True, False])
    @pytest.mark.parametrize("reverse", [True, False])
    async def test_rejection_enabling_an_alias_preserves_the_original_recipient(
        self, delegate: bool, reverse: bool
    ) -> None:
        effects: list[str] = []
        switched = False

        def alternate(ctx: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
            return switched or ctx.is_tool_approved("work", "call") is False

        def original(ctx: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
            return not alternate(ctx, agent)

        @function_tool(name_override="work", needs_approval=True, is_enabled=original)
        def first() -> str:
            effects.append("first")
            return "first"

        @function_tool(name_override="work", needs_approval=True, is_enabled=alternate)
        def second() -> str:
            effects.append("second")
            return "second"

        models = [ScriptedModel(), ScriptedModel()]
        east, west = [
            SandboxAgent[Any](name="worker", capabilities=[Memory(read=None)], model=model)
            for model in models
        ]
        tools: list[FunctionTool] = [first, second]
        if delegate:
            tools = [
                east.as_tool("work", "east", needs_approval=True, is_enabled=original),
                west.as_tool("work", "west", needs_approval=True, is_enabled=alternate),
            ]
        gates = [
            Agent[Any](
                name="gate",
                tools=list(tools),
                handoffs=[worker],
                model=ScriptedModel(
                    [
                        [
                            get_function_tool_call(
                                "work", '{"input":"go"}' if delegate else "{}", call_id="call"
                            )
                        ],
                        [get_text_message("done")],
                    ]
                ),
            )
            for worker in (east, west)
        ]
        root = Agent[Any](
            name="root",
            handoffs=[
                handoff(gates[0], tool_name_override="east"),
                handoff(gates[1], tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(gates[0], "east", call_id="go")]]),
        )
        cfg = RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.reject(state.get_interruptions()[0], rejection_message="denied by owner")
        restored = await RunState.from_string(root, state.to_string())
        if reverse:
            switched = True
            restored.approve(restored.get_interruptions()[0])
            with pytest.raises(UserError, match="different (agent tool target|local tool handler)"):
                await Runner.run(root, restored, run_config=cfg)
        else:
            result = await Runner.run(root, restored, run_config=cfg)
            assert result.final_output == "done"
            assert "denied by owner" in str(result.to_input_list())
        assert not effects
        assert all(not model.calls for model in models)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reverse_order", [False, True])
    @pytest.mark.parametrize("after_restore", ["deny", "A", "B"])
    async def test_denial_cannot_select_a_same_factory_alias_by_order(
        self, reverse_order: bool, after_restore: str
    ) -> None:
        active = "A"
        calls: list[str] = []

        def handler(label: str) -> FunctionTool:
            @function_tool(needs_approval=True, is_enabled=lambda *_: active == label)
            def act() -> str:
                calls.append(label)
                return label

            return act

        east, west = [
            Agent[Any](
                name="gate",
                tools=[handler("A"), handler("B")],
                handoffs=[SandboxAgent(name="worker", capabilities=[Memory(read=None)])],
                model=ScriptedModel(
                    [
                        [get_function_tool_call("act", "{}", call_id="act")],
                        [get_text_message("done")],
                    ]
                ),
            )
            for _ in range(2)
        ]
        root = Agent[Any](
            name="root",
            handoffs=[
                handoff(east, tool_name_override="east"),
                handoff(west, tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(east, "east", call_id="go")]]),
        )
        cfg = RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.reject(state.get_interruptions()[0], rejection_message="denied by owner")
        saved = state.to_string()
        if reverse_order:
            east.tools.reverse()
        loaded = await RunState.from_string(root, saved)
        if after_restore == "deny":
            result = await Runner.run(root, loaded, run_config=cfg)
            assert result.final_output == "done"
            assert "denied by owner" in str(result.to_input_list())
        else:
            active = after_restore
            loaded.approve(loaded.get_interruptions()[0])
            with pytest.raises(UserError, match="different local tool handler"):
                await Runner.run(root, loaded, run_config=cfg)
        assert not calls

    @pytest.mark.asyncio
    async def test_disabled_alias_preserves_completed_approval_on_resume(self) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=True)
        def unlock() -> str:
            calls.append("unlock")
            return "ok"

        @function_tool(name_override="unlock", is_enabled=False, needs_approval=True)
        def alias() -> str:
            raise AssertionError

        def enabled(ctx: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
            return ctx.is_tool_approved("unlock", "u") is True

        @function_tool(is_enabled=enabled, needs_approval=True)
        def pause() -> str:
            calls.append("pause")
            return "ok"

        east, west = [
            Agent[Any](
                name="gate",
                tools=[unlock, alias, pause],
                handoffs=[SandboxAgent(name="worker", capabilities=[Memory(read=None)])],
                model=ScriptedModel(
                    [
                        [get_function_tool_call("unlock", "{}", call_id="u")],
                        [get_function_tool_call("pause", "{}", call_id="p")],
                        [get_text_message("done")],
                    ]
                ),
            )
            for _ in range(2)
        ]
        root = Agent[Any](
            name="root",
            handoffs=[
                handoff(east, tool_name_override="east"),
                handoff(west, tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(east, "east", call_id="go")]]),
        )
        cfg = RunConfig(tracing_disabled=True)
        result = await Runner.run(root, "start", run_config=cfg)
        for _ in range(2):
            state = result.to_state()
            state.approve(state.get_interruptions()[0])
            loaded = await RunState.from_string(root, state.to_string())
            result = await Runner.run(root, loaded, run_config=cfg)
        assert result.final_output == "done"
        assert calls == ["unlock", "pause"]

    @pytest.mark.asyncio
    async def test_reused_delegate_context_preserves_ordinary_standing_grant(self) -> None:
        seen: list[bool | None] = []

        @function_tool(needs_approval=True)
        def unlock() -> str:
            return "ok"

        def enabled(ctx: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
            seen.append(ctx.is_tool_approved("unlock", "future"))
            return True

        east, west = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_text_message("response")]]),
            )
            for _ in range(2)
        ]
        root = Agent[Any](
            name="parent",
            tools=[
                unlock,
                east.as_tool("east", "east", is_enabled=enabled, needs_approval=True),
                west.as_tool("west", "west"),
            ],
            model=ScriptedModel(
                [
                    [
                        get_function_tool_call("unlock", "{}", call_id="u"),
                        get_function_tool_call("east", '{"input":"go"}', call_id="e"),
                    ],
                    [get_text_message("done")],
                    [get_text_message("fresh")],
                ]
            ),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        for item in state.get_interruptions():
            state.approve(item, always_approve=True)
        result = await Runner.run(root, state, run_config=cfg)
        assert result.context_wrapper.is_tool_approved("unlock", "future") is True
        seen.clear()
        again = await Runner.run(root, "fresh", context=result.context_wrapper, run_config=cfg)
        assert seen and all(seen)
        assert again.context_wrapper.is_tool_approved("unlock", "future") is True

    @pytest.mark.asyncio
    async def test_gateway_delegating_back_to_root_keeps_its_session(self) -> None:
        from agents.sandbox.capabilities import Shell
        from agents.sandbox.types import ExecResult

        def configure(tools: Any) -> None:
            tools.exec_command.needs_approval = True

        workers = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None), Shell(configure_tools=configure)],
                model=ScriptedModel(
                    [[get_function_tool_call("exec_command", '{"cmd":"pwd"}', call_id="task")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        sessions = [
            scripted_sandbox_session(
                [{"method": "exec", "result": ExecResult(stdout=label, stderr=b"", exit_code=0)}]
            )
            for label in (b"east", b"west")
        ]
        root = Agent[Any](name="root")

        def gateway(index: int) -> Agent[Any]:
            cfg = RunConfig(
                tracing_disabled=True, sandbox=SandboxRunConfig(session=sessions[index])
            )
            return Agent(
                name="gateway",
                tools=[root.as_tool("act", "work", failure_error_function=None, run_config=cfg)],
                model=ScriptedModel(
                    [[get_function_tool_call("act", '{"input":"go"}', call_id="go")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )

        east, west = gateway(0), gateway(1)
        root.handoffs = [
            handoff(w, tool_name_override=k)
            for w, k in zip([east, west, *workers], ["east", "west", "one", "two"], strict=True)
        ]
        root.model = ScriptedModel(
            [
                [get_handoff_tool_call(east, "east", call_id="e")],
                [get_handoff_tool_call(workers[0], "one", call_id="o")],
            ]
        )
        cfg = RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "start", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        root.handoffs.reverse()
        restored = await RunState.from_string(root, saved)
        await Runner.run(root, restored, run_config=cfg)
        assert [s.remaining_steps for s in sessions] == [0, 1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("replace", [False, True])
    async def test_standing_delegate_approval_on_return_to_root(self, replace: bool) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=True)
        def act(input: str) -> str:
            calls.append("local")
            return input

        @function_tool(needs_approval=True)
        def pause() -> str:
            calls.append("pause")
            return "ok"

        a = SandboxAgent[Any](
            name="worker",
            capabilities=[Memory(read=None)],
            model=ScriptedModel(
                [
                    [get_function_tool_call("act", '{"input":"go"}', call_id="first")],
                    [get_function_tool_call("pause", "{}", call_id="pause")],
                    [get_function_tool_call("act", '{"input":"go"}', call_id="later")],
                    [get_text_message("done")],
                ]
            ),
        )
        b = a.clone()
        root = Agent[Any](
            name="root",
            model=ScriptedModel(
                [
                    [get_handoff_tool_call(a, "left", call_id="go")],
                    [get_text_message("original")],
                    [get_text_message("original")],
                ]
            ),
            handoffs=[
                handoff(a, tool_name_override="left"),
                handoff(b, tool_name_override="right"),
            ],
        )
        a.tools = [
            root.as_tool("act", "work", needs_approval=True, failure_error_function=None),
            pause,
        ]
        b.tools = list(a.tools)
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "start", run_config=cfg)).to_state()
        assert [i.tool_name for i in state.get_interruptions()] == ["act"]
        state.approve(state.get_interruptions()[0], always_approve=True)
        result = await Runner.run(root, state, run_config=cfg)
        assert [i.tool_name for i in result.interruptions] == ["pause"]
        saved = result.to_state().to_string()
        root.handoffs.reverse()
        if replace:
            a.tools = b.tools = [act, pause]
            with pytest.raises(UserError, match="original SDK"):
                await RunState.from_string(root, saved)
            assert not calls
            return
        restored = await RunState.from_string(root, saved)
        restored.approve(restored.get_interruptions()[0])
        final = await Runner.run(root, restored, run_config=cfg)
        assert final.final_output == "done"
        assert calls == ["pause"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("source", ["capability", "switched_session"])
    async def test_paused_child_keeps_original_delegate(self, stream: bool, source: str) -> None:
        from agents.sandbox.capabilities import Shell
        from agents.sandbox.types import ExecResult

        def configure(tools: Any) -> None:
            tools.exec_command.needs_approval = True

        sessions = [
            scripted_sandbox_session(
                [{"method": "exec", "result": ExecResult(stdout=label, stderr=b"", exit_code=0)}]
            )
            for label in (b"east", b"other")
        ]
        child = SandboxAgent[Any](
            name="child",
            capabilities=[Shell(configure_tools=configure)],
            model=ScriptedModel(
                [[get_function_tool_call("exec_command", '{"cmd":"pwd"}', call_id="act")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )

        def wrapper(index: int) -> FunctionTool:
            return child.as_tool(
                "delegate",
                "work",
                failure_error_function=None,
                run_config=RunConfig(
                    tracing_disabled=True, sandbox=SandboxRunConfig(session=sessions[index])
                ),
            )

        original = wrapper(0)

        class Plugin(Capability):
            type: str = "plugin"

            def tools(self) -> list[Tool]:
                return [original]

        a, b = [
            SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks(),
                capabilities=[Memory(read=None), *([Plugin()] if source == "capability" else [])],
                tools=[] if source == "capability" else [original],
                model=ScriptedModel(
                    [[get_function_tool_call("delegate", '{"input":"go"}', call_id="d")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[handoff(a, tool_name_override="east"), handoff(b, tool_name_override="west")],
            model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="go")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )

        async def run(value: Any) -> Any:
            if not stream:
                return await Runner.run(root, value, run_config=cfg)
            result = Runner.run_streamed(root, value, run_config=cfg)
            async for _ in result.stream_events():
                pass
            return result

        state = (await run("go")).to_state()
        if source == "switched_session":
            state = await RunState.from_string(root, state.to_string())
            a.tools = b.tools = [wrapper(1)]
            with pytest.raises(UserError, match="agent tool registration"):
                await run(state)
            assert [s.remaining_steps for s in sessions] == [1, 1]
            a.tools = b.tools = [original]
        for _ in range(2):
            state = (await run(state)).to_state()
            assert [i.tool_name for i in state.get_interruptions()] == ["exec_command"]
        state.approve(state.get_interruptions()[0])
        assert not (await run(state)).interruptions
        assert [s.remaining_steps for s in sessions] == [0, 1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mode", ["same", "disabled", "replace", "replace_live", "edit", "duplicate_on_load"]
    )
    async def test_nested_memory_root_binds_delegate(self, mode: str) -> None:
        from agents.sandbox.capabilities import Shell
        from agents.sandbox.types import ExecResult

        def configure(tools: Any) -> None:
            tools.exec_command.needs_approval = True

        sessions = [
            scripted_sandbox_session(
                [{"method": "exec", "result": ExecResult(stdout=label, stderr=b"", exit_code=0)}]
            )
            for label in (b"east", b"west")
        ]
        root, peer = [
            SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks(),
                capabilities=[Memory(read=None), Shell(configure_tools=configure)],
                model=ScriptedModel([[action]]),
                tool_use_behavior="stop_on_first_tool",
            )
            for action in [
                get_function_tool_call("delegate", '{"input":"go"}', call_id="start"),
                get_function_tool_call("exec_command", '{"cmd":"pwd"}', call_id="action"),
            ]
        ]
        gate = Agent[Any](
            name="gate",
            handoffs=[
                handoff(root, tool_name_override="back", is_enabled=False),
                handoff(peer, tool_name_override="work"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(peer, "work", call_id="go")]]),
        )

        def wrapper(index: int) -> FunctionTool:
            return gate.as_tool(
                "delegate",
                "work",
                run_config=RunConfig(
                    tracing_disabled=True, sandbox=SandboxRunConfig(session=sessions[index])
                ),
                failure_error_function=None,
            )

        original, other = wrapper(0), wrapper(1)
        other.is_enabled = False
        root.tools = peer.tools = [original, other] if mode == "disabled" else [original]
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "begin", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        if mode == "disabled":
            with pytest.raises(UserError, match="distinct tool names"):
                state.to_string()
        elif mode == "duplicate_on_load":
            saved = state.to_string()
            root.tools = peer.tools = [original, other]
            with pytest.raises(UserError, match="original SDK|distinct tool names"):
                await RunState.from_string(root, saved)
        else:
            if mode != "replace_live":
                state = await RunState.from_string(root, state.to_string(strict_context=True))
            if mode == "same":
                done = await Runner.run(root, state, run_config=cfg)
                assert not done.interruptions
                assert [s.remaining_steps for s in sessions] == [0, 1]
                return
            if mode == "edit":
                original.on_invoke_tool = other.on_invoke_tool
            else:
                other.is_enabled = True
                root.tools = peer.tools = [other]
            with pytest.raises(UserError, match="agent tool registration|original SDK"):
                await Runner.run(root, state, run_config=cfg)
        assert [s.remaining_steps for s in sessions] == [1, 1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("approve_first", [False, True])
    @pytest.mark.parametrize("back", [False, True])
    async def test_child_memory_graph_links_parent_request(
        self, approve_first: bool, back: bool
    ) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=True)
        def act() -> str:
            calls.append("peer")
            return "ok"

        peer = SandboxAgent[Any](
            name="worker",
            tools=[act],
            capabilities=[Memory(read=None)],
            model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="execute")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        root = SandboxAgent[Any](
            name="worker",
            capabilities=[Memory(read=None)],
            model=ScriptedModel(
                [[get_function_tool_call("delegate", '{"input":"go"}', call_id="delegate")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        gate = Agent[Any](
            name="gate",
            handoffs=[
                *([handoff(root, tool_name_override="back", is_enabled=False)] if back else []),
                handoff(peer, tool_name_override="work"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(peer, "work", call_id="go")]]),
        )
        root.tools = [gate.as_tool("delegate", "Work", failure_error_function=None)]
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "begin", run_config=cfg)).to_state()
        if approve_first:
            state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        legacy = json.loads(saved)
        child = legacy["last_processed_response"]["functions"][0]["agent_run_state"]
        if back:
            for part in (legacy, child):
                del part["memory_agent_identities_v1"]
                del part["mcp_approval_agents"]
                part["$schemaVersion"] = "1.26"
            with pytest.raises(UserError, match="original SDK"):
                await RunState.from_json(root, legacy)
        else:
            assert all("memory_agent_identities_v1" not in part for part in (legacy, child))
        restored = await RunState.from_string(root, saved)
        if not approve_first:
            restored.approve(restored.get_interruptions()[0])
        result = await Runner.run(root, restored, run_config=cfg)
        assert not result.interruptions
        assert calls == ["peer"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("saved", [False, True])
    @pytest.mark.parametrize(
        "switch",
        [
            "never",
            "before",
            "disabled",
            "after",
            "return",
            "return_saved",
            "return_peer",
            "return_peer_saved",
            "selected",
            "selected_saved",
            "selected_changed",
            "selected_changed_saved",
        ],
    )
    @pytest.mark.parametrize("sticky", [False, True])
    async def test_reconstructed_invoker_is_bound_after_discovery(
        self, saved: bool, switch: str, sticky: bool
    ) -> None:
        calls: list[str] = []
        enabled = True
        available = True

        def graph(restoring: bool = False) -> Agent[Any]:
            @function_tool(needs_approval=True)
            def act() -> str:
                calls.append("other")
                return "no"

            def handler(label: str) -> FunctionTool:
                @function_tool(needs_approval=True, name_override="act")
                def chosen() -> str:
                    calls.append(label)
                    return "ok"

                return chosen

            chosen = handler("approved")
            original = (
                handler("other").on_invoke_tool
                if switch.startswith("selected_changed")
                else act.on_invoke_tool
            )

            def choose(*_: Any) -> bool:
                if available or switch.startswith("selected"):
                    act.on_invoke_tool = chosen.on_invoke_tool if enabled else original
                return available

            @function_tool(name_override="act", needs_approval=True, is_enabled=False)
            def peer() -> str:
                calls.append("peer")
                return "no"

            act.is_enabled = choose
            a, b = [
                SandboxAgent[Any](
                    name="worker",
                    capabilities=[Memory(read=None)],
                    tools=[act, peer] if switch.startswith("return_peer") else [act],
                    model=ScriptedModel(
                        [
                            [
                                get_function_tool_call(
                                    "act", "{}", call_id="next" if restoring else "work"
                                )
                            ],
                            [get_text_message("done")],
                        ]
                    ),
                    tool_use_behavior="run_llm_again" if sticky else "stop_on_first_tool",
                )
                for _ in range(2)
            ]
            return Agent(
                name="root",
                handoffs=[
                    handoff(a, tool_name_override="east"),
                    handoff(b, tool_name_override="west"),
                ],
                model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="go")]]),
            )

        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(graph(), "go", run_config=cfg)).to_state()
        if saved:
            state.approve(state.get_interruptions()[0], always_approve=sticky)
        root = graph(restoring=True)
        snapshot = state.to_string()
        if switch in ("before", "disabled"):
            enabled = False
            if switch == "disabled":
                available = False
                unavailable = await RunState.from_string(root, snapshot)
                snapshot = unavailable.to_string()
                available = True
            with pytest.raises(UserError, match="different local tool handler"):
                changed = await RunState.from_string(root, snapshot)
                if not saved:
                    changed.approve(changed.get_interruptions()[0], always_approve=sticky)
                await Runner.run(root, changed, run_config=cfg)
            assert not calls
            return
        available = not switch.startswith(("return", "selected"))
        restored = await RunState.from_string(root, snapshot)
        if switch.endswith("_saved"):
            restored = await RunState.from_string(root, restored.to_string())
        available = True
        if not saved:
            restored.approve(restored.get_interruptions()[0], always_approve=sticky)
        if switch == "after" or switch.startswith("selected_changed"):
            enabled = False
            with pytest.raises(UserError, match="different local tool handler"):
                await Runner.run(root, restored, run_config=cfg)
            assert not calls
        else:
            resumed = await Runner.run(root, restored, run_config=cfg)
            if sticky and switch.startswith("return_peer"):
                assert calls == ["approved"]
                assert [i.tool_name for i in resumed.interruptions] == ["act"]
                return
            assert not resumed.interruptions
            assert calls == ["approved"] * (2 if sticky else 1)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("copy_tool", [False, True])
    @pytest.mark.parametrize("sibling", [False, True])
    async def test_disabled_public_registration_between_resumes(
        self, copy_tool: bool, sibling: bool
    ) -> None:
        calls: list[str] = []
        stage = "initial"

        def graph() -> Agent[Any]:
            @function_tool(needs_approval=True)
            def act() -> str:
                calls.append("original")
                return "ok"

            @function_tool(name_override="act", needs_approval=True)
            def chosen() -> str:
                calls.append("chosen")
                return "ok"

            @function_tool(needs_approval=True)
            def pause() -> str:
                calls.append("pause")
                return "ok"

            def choose(*_: Any) -> bool:
                if not copy_tool and stage != "load":
                    act.on_invoke_tool = chosen.on_invoke_tool
                return stage in ("initial", "enabled")

            act.is_enabled = choose
            tools: list[Tool] = [act, pause]
            if copy_tool:
                tools.append(replace(act, is_enabled=False))
            actions = [get_function_tool_call("act", "{}", call_id="work")]
            if sibling:
                actions.append(get_function_tool_call("pause", "{}", call_id="sibling"))
            a, b = [
                SandboxAgent[Any](
                    name="worker",
                    capabilities=[Memory(read=None)],
                    tools=tools,
                    model=ScriptedModel(
                        ([actions] if stage == "initial" else []) + [[get_text_message("done")]]
                    ),
                )
                for _ in range(2)
            ]
            return Agent(
                name="root",
                handoffs=[
                    handoff(a, tool_name_override="east"),
                    handoff(b, tool_name_override="west"),
                ],
                model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="go")]]),
            )

        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(graph(), "go", run_config=cfg)).to_state()
        stage = "load"
        root = graph()
        state = await RunState.from_string(root, state.to_string())
        if sibling:
            state.approve(state.get_interruptions()[1])
        stage = "disabled"
        state = (await Runner.run(root, state, run_config=cfg)).to_state()
        assert [i.tool_name for i in state.get_interruptions()] == ["act"]
        state.approve(state.get_interruptions()[0])
        stage = "enabled"
        state.to_string()
        result = await Runner.run(root, state, run_config=cfg)
        assert not result.interruptions
        assert calls == (["pause"] if sibling else []) + ["original" if copy_tool else "chosen"]

    @pytest.mark.asyncio
    async def test_disabled_namespace_keeps_its_own_selection(self) -> None:
        calls: list[str] = []
        active = True

        def make(label: str) -> FunctionTool:
            @function_tool(needs_approval=True)
            def act() -> str:
                calls.append(label)
                return label

            return act

        template = make("template")

        actions = {name: make(name) for name in ("preview", "apply")}

        def declare(name: str) -> FunctionTool:
            [tool] = tool_namespace(name=name, description=name, tools=[template])
            action = actions[name]

            def select(_: RunContextWrapper[Any], owner: Agent[Any]) -> bool:
                tool.on_invoke_tool = action.on_invoke_tool
                return active

            tool.is_enabled = select
            return tool

        left, right = [
            Agent[Any](
                name="gateway",
                instructions=str(i),
                tools=[declare("preview"), declare("apply")],
                handoffs=[SandboxAgent(name="worker", capabilities=[Memory(read=None)])],
                model=ScriptedModel(
                    [[get_function_tool_call("act", "{}", call_id="work", namespace="preview")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            for i in range(2)
        ]
        root = Agent[Any](
            name="root",
            handoffs=[
                handoff(left, tool_name_override="left"),
                handoff(right, tool_name_override="right"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(left, "left", call_id="go")]]),
        )
        cfg = RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "start", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        left.tools = [declare("preview"), declare("apply")]
        active = False
        state = await RunState.from_string(root, saved)
        active = True
        await Runner.run(root, state, run_config=cfg)
        assert calls == ["preview"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sticky", [False, True])
    @pytest.mark.parametrize("fail", [False, True])
    @pytest.mark.parametrize("parent", [False, True])
    async def test_shared_discovery_predicate_isolates_rebuilt_owners(
        self, sticky: bool, fail: bool, parent: bool
    ) -> None:
        from agents.run_state import _live_public_invokers

        calls: list[str] = []
        break_lookup = False

        def graph() -> tuple[Agent[Any], Agent[Any]]:
            def enabled(_: RunContextWrapper[Any], owner: Agent[Any]) -> bool:
                if break_lookup and owner is (root if parent else west):
                    current, other = west.tools[0], east.tools[0]
                    assert isinstance(current, FunctionTool) and isinstance(other, FunctionTool)
                    current.on_invoke_tool = other.on_invoke_tool
                    raise RuntimeError("failed discovery")
                return True

            def worker(side: str) -> Agent[Any]:
                @function_tool(needs_approval=True, is_enabled=enabled)
                def act() -> str:
                    calls.append(side)
                    return side

                return Agent[Any](
                    name="gateway",
                    instructions=side,
                    tools=[act],
                    handoffs=[SandboxAgent(name="worker", capabilities=[Memory(read=None)])],
                    model=ScriptedModel([[get_function_tool_call("act", "{}", call_id=side)]]),
                    tool_use_behavior="stop_on_first_tool",
                )

            east, west = worker("east"), worker("west")
            root = Agent[Any](
                name="parent",
                tools=[
                    worker.as_tool(side, side, failure_error_function=None)
                    for worker, side in [(east, "east"), (west, "west")]
                ],
                model=ScriptedModel(
                    [
                        [
                            get_function_tool_call(side, '{"input":"go"}', call_id="go" + side)
                            for side in ("east", "west")
                        ]
                    ]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            if parent:
                root.tools.append(west.tools[0])
            return root, west

        cfg = RunConfig(tracing_disabled=True)
        root, west = graph()
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        assert len(state.get_interruptions()) == 2
        state.approve(
            next(item for item in state.get_interruptions() if item.agent is west),
            always_approve=sticky,
        )
        saved = state.to_string()
        root, west = graph()
        tool = west.tools[0]
        assert isinstance(tool, FunctionTool)
        if fail:
            break_lookup = True
            with pytest.raises(RuntimeError):
                await RunState.from_string(root, saved)
            break_lookup = False
            west = west.clone(tools=[replace(tool)])
            root.tools[1] = west.as_tool("west", "west", failure_error_function=None)
            with pytest.raises(UserError, match="different local tool handler"):
                restored = await RunState.from_string(root, saved)
                await Runner.run(root, restored, run_config=cfg)
            assert not calls
        else:
            restored = await RunState.from_string(root, saved)
            result = await Runner.run(root, restored, run_config=cfg)
            assert calls == ["west"]
            assert len(result.interruptions) == 1
        assert id(tool.is_enabled) not in _live_public_invokers

    @pytest.mark.asyncio
    @pytest.mark.parametrize("namespace", [None, "accounts"])
    @pytest.mark.parametrize("stage", ["load", "resume"])
    @pytest.mark.parametrize("change", ["unrelated", "rewrap", "copy", "rename"])
    async def test_parent_lookup_keeps_each_worker_declaration(
        self, namespace: str | None, stage: str, change: str
    ) -> None:
        calls: list[str] = []
        fail = False

        def graph() -> tuple[Agent[Any], Agent[Any], Agent[Any]]:
            def worker(label: str) -> Agent[Any]:
                def build(name: str) -> FunctionTool:
                    @function_tool(name_override=name, needs_approval=True)
                    def act() -> str:
                        calls.append(label)
                        return label

                    return act

                tools = [build("act"), build("other")]
                if namespace:
                    tools = list(tool_namespace(name=namespace, description="tools", tools=tools))
                return Agent[Any](
                    name="gateway",
                    instructions=label,
                    tools=tools,
                    handoffs=[SandboxAgent(name="worker", capabilities=[Memory(read=None)])],
                    model=ScriptedModel(
                        [[get_function_tool_call("act", "{}", call_id="work", namespace=namespace)]]
                    ),
                    tool_use_behavior="stop_on_first_tool",
                )

            east, west = worker("east"), worker("west")

            def enabled(_: RunContextWrapper[Any], owner: Agent[Any]) -> bool:
                if fail:
                    source, target = (west, east) if change == "unrelated" else (east, west)
                    to, other = target.tools[0], source.tools[0]
                    assert isinstance(to, FunctionTool) and isinstance(other, FunctionTool)
                    if change == "rename":
                        alternate = target.tools[1]
                        assert isinstance(alternate, FunctionTool)
                        to.name, alternate.name = alternate.name, to.name
                    else:
                        to.on_invoke_tool = other.on_invoke_tool
                    raise asyncio.CancelledError
                return True

            root = Agent[Any](
                name="root",
                tools=[
                    east.as_tool("east", "work", is_enabled=enabled),
                    west.as_tool("west", "work", failure_error_function=None),
                ],
                model=ScriptedModel(
                    [[get_function_tool_call("west", '{"input":"go"}', call_id="delegate")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            return root, west, east

        cfg = RunConfig(tracing_disabled=True)
        root, _, _ = graph()
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=stage == "resume")
        saved = state.to_string()
        root, west, east = graph()
        east_tool = east.tools[0]
        assert isinstance(east_tool, FunctionTool)
        original = replace(east_tool)
        if stage == "resume":
            loaded = await RunState.from_string(root, saved)
            fail = True
            with pytest.raises(asyncio.CancelledError):
                await Runner.run(root, loaded, run_config=cfg)
        else:
            fail = True
            with pytest.raises(asyncio.CancelledError):
                await RunState.from_string(root, saved)
        fail = False
        east.tools[0] = original
        if change == "unrelated":
            restored = await RunState.from_string(root, saved)
            await Runner.run(root, restored, run_config=cfg)
            assert calls == ["west"]
            return

        if change == "rename":
            with pytest.raises(UserError, match="different local tool handler"):
                restored = await RunState.from_string(root, saved)
                await Runner.run(root, restored, run_config=cfg)
            assert not calls
            return

        current = west.tools[0]
        assert isinstance(current, FunctionTool)
        copied = replace(current)
        if change == "rewrap":
            copied = function_tool(current.__wrapped__, needs_approval=True)
            if namespace:
                [copied] = tool_namespace(name=namespace, description="tools", tools=[copied])
        west = west.clone(tools=[copied])
        root.tools[1] = west.as_tool("west", "work", failure_error_function=None)
        with pytest.raises(UserError, match="different local tool handler"):
            restored = await RunState.from_string(root, saved)
            await Runner.run(root, restored, run_config=cfg)
        assert not calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize("namespace", [None, "accounts"])
    @pytest.mark.parametrize("rebuild", [False, True])
    @pytest.mark.parametrize("sticky", [False, True])
    async def test_rebuilt_registration_keeps_the_same_application_function(
        self, namespace: str | None, rebuild: bool, sticky: bool
    ) -> None:
        calls: list[str] = []

        def visible(_: RunContextWrapper[Any], owner: Agent[Any]) -> bool:
            # Refreshing the list with an equivalent wrapper must not poison
            # the live root for the next independent restore.
            tool = owner.tools[0]
            assert isinstance(tool, FunctionTool)
            owner.tools = [replace(tool)]
            return True

        def read() -> str:
            calls.append("read")
            return "read"

        def graph() -> Agent[Any]:
            def gateway(side: str) -> Agent[Any]:
                def read_side() -> str:
                    calls.append(side)
                    return side

                tool = function_tool(
                    read_side if rebuild else read,
                    name_override="read",
                    needs_approval=True,
                    is_enabled=visible,
                )
                if namespace:
                    [tool] = tool_namespace(name=namespace, description="tools", tools=[tool])
                return Agent[Any](
                    name="gateway",
                    instructions=side,
                    tools=[tool],
                    handoffs=[SandboxAgent(name="worker", capabilities=[Memory(read=None)])],
                    model=ScriptedModel(
                        [
                            [
                                get_function_tool_call(
                                    "read", "{}", call_id="read", namespace=namespace
                                )
                            ]
                        ]
                    ),
                    tool_use_behavior="stop_on_first_tool",
                )

            left, right = gateway("left"), gateway("right")
            return Agent[Any](
                name="parent",
                handoffs=[
                    handoff(left, tool_name_override="left"),
                    handoff(right, tool_name_override="right"),
                ],
                model=ScriptedModel([[get_handoff_tool_call(left, "left", call_id="go")]]),
            )

        cfg = RunConfig(tracing_disabled=True)
        rebuilt = graph()
        from agents.run_state import _live_public_invokers

        # Independent checkpoints from the same factory can use one routing
        # root while the workers and their static closures are rebuilt.
        for host in (rebuilt, rebuilt, rebuilt.clone()):
            state = (await Runner.run(graph(), "go", run_config=cfg)).to_state()
            state.approve(state.get_interruptions()[0], always_approve=sticky)
            host.handoffs = list(reversed(graph().handoffs))
            loaded = await RunState.from_string(host, state.to_string())
            await Runner.run(host, loaded, run_config=cfg)
            assert not _live_public_invokers[id(host)].routes
            assert not _live_public_invokers[id(loaded._current_agent)].declarations
        assert calls == ["left" if rebuild else "read"] * 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stage", ["save", "live", "loaded"])
    @pytest.mark.parametrize("same", [True, False])
    @pytest.mark.parametrize("sticky", [True, False])
    async def test_rewrapping_a_pending_function_preserves_only_its_own_approval(
        self, stage: str, same: bool, sticky: bool
    ) -> None:
        from collections.abc import Callable

        calls: list[str] = []

        def make(label: str) -> Callable[[], str]:
            def read() -> str:
                calls.append(label)
                return label

            return read

        fn = make("original")

        def gateway(side: str) -> Agent[Any]:
            return Agent[Any](
                name="gateway",
                instructions=side,
                tools=[function_tool(fn, needs_approval=True)],
                handoffs=[SandboxAgent(name="worker", capabilities=[Memory(read=None)])],
                model=ScriptedModel([[get_function_tool_call("read", "{}", call_id="r")]]),
                tool_use_behavior="stop_on_first_tool",
            )

        left, right = gateway("left"), gateway("right")
        root = Agent[Any](
            name="root",
            handoffs=[
                handoff(left, tool_name_override="left"),
                handoff(right, tool_name_override="right"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(left, "left", call_id="h")]]),
        )
        cfg = RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=sticky)
        if stage == "loaded":
            state = await RunState.from_string(root, state.to_string())
        left.tools = [function_tool(fn if same else make("replacement"), needs_approval=True)]

        async def resume() -> None:
            pending = (
                await RunState.from_string(root, state.to_string()) if stage == "save" else state
            )
            await Runner.run(root, pending, run_config=cfg)

        if same:
            await resume()
            assert calls == ["original"]
        else:
            with pytest.raises(UserError, match="different local tool handler"):
                await resume()
            assert calls == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("save", [False, True])
    @pytest.mark.parametrize("switch", [False, True])
    @pytest.mark.parametrize("sticky", [False, True])
    @pytest.mark.parametrize(
        "alias",
        [
            "none",
            "delegate",
            "local",
            "same_factory",
            "retained",
            "live_factory",
            "new_factory",
            "selected_factory",
            "partial",
        ],
    )
    async def test_capability_selection_on_rebind(
        self, save: bool, switch: bool, sticky: bool, alias: str
    ) -> None:
        calls: list[str] = []
        alternate = True
        first = True
        original: tuple[FunctionTool, FunctionTool] | None = None

        async def preview(client: list[str], ctx: RunContextWrapper[Any], args: str) -> str:
            client.append("chosen")
            return "ok"

        async def apply_changes(client: list[str], ctx: RunContextWrapper[Any], args: str) -> str:
            client.append("other")
            return "other"

        def manual(callback: Any) -> FunctionTool:
            return FunctionTool(
                name="act",
                description="work",
                params_json_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                needs_approval=True,
                on_invoke_tool=partial(callback, calls),
            )

        selected_partial = manual(preview)

        class Pick(Capability):
            type: str = "pick"

            def tools(self) -> list[Tool]:
                nonlocal original
                if alias == "partial":
                    return [selected_partial if alternate else manual(apply_changes)]

                @function_tool(needs_approval=True)
                def act() -> str:
                    calls.append("other")
                    return "other"

                @function_tool(name_override="act", needs_approval=True)
                def chosen() -> str:
                    calls.append("chosen")
                    return "ok"

                if alias.endswith("_factory"):

                    def make(label: str) -> FunctionTool:
                        @function_tool(name_override="act", needs_approval=True)
                        def run() -> str:
                            calls.append(label)
                            return label

                        return run

                    chosen, act = make("chosen"), make("other")
                    if alias == "selected_factory":
                        if original is None:
                            original = (chosen, act)
                        preview_tool, commit_tool = original

                        def select(ctx: RunContextWrapper[Any], owner: Agent[Any]) -> bool:
                            selected = preview_tool if alternate else commit_tool
                            chosen.on_invoke_tool = selected.on_invoke_tool
                            return True

                        # Start each bind with a different template, including
                        # the first one. Only the actual selected callback is stable.
                        chosen = make("template")
                        chosen.is_enabled = select
                        return [chosen]
                if alias == "live_factory":
                    if original is None:
                        original = chosen, act
                    chosen, act = original
                if (
                    (first and alias in ("local", "same_factory"))
                    or alias in ("retained", "live_factory")
                    or (not first and alias == "new_factory")
                ):
                    chosen.is_enabled = alternate
                    act.is_enabled = not alternate
                    return [chosen, act]
                return [chosen if alternate else act]

        a, b = [
            SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks(),
                capabilities=[Memory(read=None), Pick()],
                tools=[Agent[Any](name="disabled").as_tool("act", "act", is_enabled=False)]
                if alias == "delegate"
                else [],
                model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="work")]]),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[handoff(a, tool_name_override="east"), handoff(b, tool_name_override="west")],
            model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="go")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=sticky)
        alternate = not switch
        first = False
        if save:
            state = await RunState.from_string(root, state.to_string())
        if switch or alias in ("same_factory", "new_factory"):
            with pytest.raises(UserError, match="different local tool handler"):
                await Runner.run(root, state, run_config=cfg)
            assert not calls
        else:
            await Runner.run(root, state, run_config=cfg)
            assert calls == ["chosen"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("change", [False, True])
    @pytest.mark.parametrize("shared_factory", [False, True])
    async def test_restored_memory_invoker_after_an_intervening_handoff(
        self, change: bool, shared_factory: bool
    ) -> None:
        calls: list[str] = []
        alternate = True

        def graph(resume: bool) -> Agent[Any]:
            def make_tool(label: str) -> FunctionTool:
                @function_tool(needs_approval=True)
                def act() -> str:
                    calls.append(label)
                    return label

                return act

            @function_tool(name_override="act", needs_approval=True)
            def different() -> str:
                calls.append("chosen")
                return "ok"

            act = make_tool("default")
            chosen = make_tool("chosen") if shared_factory else different
            initial = act.on_invoke_tool

            def select(*args: Any) -> bool:
                act.on_invoke_tool = chosen.on_invoke_tool if alternate else initial
                return True

            act.is_enabled = select

            @function_tool(needs_approval=True)
            def pause() -> str:
                return "ok"

            wait: Agent[Any] = Agent(name="wait", tools=[pause])
            a, b = [
                SandboxAgent[Any](
                    name="worker",
                    hooks=AgentHooks(),
                    capabilities=[Memory(read=None)],
                    tools=[act],
                    handoffs=[wait],
                    model=ScriptedModel(
                        (
                            []
                            if resume
                            else [
                                [get_function_tool_call("act", "{}", call_id="a")],
                                [get_handoff_tool_call(wait, call_id="out")],
                            ]
                        )
                        + [
                            [get_function_tool_call("act", "{}", call_id="b")],
                            [get_text_message("done")],
                        ]
                    ),
                )
                for _ in range(2)
            ]
            wait.handoffs = [handoff(a, tool_name_override="back")]
            wait.model = ScriptedModel(
                ([] if resume else [[get_function_tool_call("pause", "{}", call_id="pause")]])
                + [[get_handoff_tool_call(a, "back", call_id="return")]]
            )
            return Agent(
                name="root",
                handoffs=[
                    handoff(a, tool_name_override="east"),
                    handoff(b, tool_name_override="west"),
                ],
                model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="start")]]),
            )

        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        root = graph(False)
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=True)
        state = (await Runner.run(root, state, run_config=cfg)).to_state()
        assert [i.tool_name for i in state.get_interruptions()] == ["pause"]
        root = graph(True)
        state = await RunState.from_string(root, state.to_string())
        state = await RunState.from_string(root, state.to_string())
        state.approve(state.get_interruptions()[0])
        alternate = not change
        result = await Runner.run(root, state, run_config=cfg)
        # A new graph with same-name closures has no live evidence to
        # distinguish them. Ask again even if it selected the same label.
        needs_approval = change or shared_factory
        assert calls == (["chosen"] if needs_approval else ["chosen", "chosen"])
        assert bool(result.interruptions) is needs_approval

    @pytest.mark.asyncio
    @pytest.mark.parametrize("saved", [False, True])
    @pytest.mark.parametrize("hooked", [False, True])
    async def test_enclosing_routes_keep_a_shared_leaf_session(
        self, saved: bool, hooked: bool
    ) -> None:
        from agents.sandbox.capabilities import Shell
        from agents.sandbox.types import ExecResult

        def configure(tools: Any) -> None:
            tools.exec_command.needs_approval = True

        leaf = SandboxAgent[Any](
            name="worker",
            hooks=AgentHooks(),
            capabilities=[Memory(read=None), Shell(configure_tools=configure)],
            model=ScriptedModel(
                [[get_function_tool_call("exec_command", '{"cmd":"pwd"}', call_id="c")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        other = leaf.clone(hooks=AgentHooks())
        sessions = [
            scripted_sandbox_session(
                [{"method": "exec", "result": ExecResult(stdout=label, stderr=b"", exit_code=0)}]
            )
            for label in [b"east", b"west"]
        ]

        def gate(index: int) -> Agent[Any]:
            cfg = RunConfig(
                tracing_disabled=True, sandbox=SandboxRunConfig(session=sessions[index])
            )
            wrapper = leaf.as_tool("delegate", "work", run_config=cfg, failure_error_function=None)
            return Agent(
                name="gate",
                hooks=AgentHooks() if hooked else None,
                tools=[wrapper],
                model=ScriptedModel(
                    [[get_function_tool_call("delegate", '{"input":"go"}', call_id="act")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )

        a, b = gate(0), gate(1)
        router: Agent[Any] = Agent(
            name="router",
            handoffs=[handoff(a, tool_name_override="east"), handoff(b, tool_name_override="west")],
            model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="hand")]]),
        )
        root: Agent[Any] = Agent(
            name="root",
            tools=[
                router.as_tool("route", "work", failure_error_function=None),
                other.as_tool("other", "work"),
            ],
            model=ScriptedModel(
                [[get_function_tool_call("route", '{"input":"go"}', call_id="work")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        config = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=config)).to_state()
        if saved:
            state.approve(state.get_interruptions()[0])
        payload = state.to_string()
        router.handoffs.reverse()
        restored = await RunState.from_string(root, payload)
        if not saved:
            restored.approve(restored.get_interruptions()[0])
        done = await Runner.run(root, restored, run_config=config)
        assert not done.interruptions
        assert [session.remaining_steps for session in sessions] == [0, 1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("save", [True, False])
    @pytest.mark.parametrize("partial", [True, False])
    @pytest.mark.parametrize("reverse", [True, False])
    async def test_returning_sibling_requests_keep_separate_owners(
        self, save: bool, partial: bool, reverse: bool
    ) -> None:
        workers = [
            SandboxAgent[Any](
                name="worker",
                instructions=side,
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_text_message(side)]]),
            )
            for side in ("east", "west")
        ]

        def request(name: str, call_id: str) -> Any:
            return get_function_tool_call(name, '{"input":"go"}', call_id=call_id)

        calls = [request("east", "shared"), request("route", "other")]
        if reverse:
            calls.reverse()
        root: Agent[Any] = Agent(
            name="root",
            model=ScriptedModel([calls, [request("west", "shared")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        router: Agent[Any] = Agent(
            name="router",
            handoffs=[root],
            model=ScriptedModel([[get_handoff_tool_call(root, call_id="back")]]),
        )
        root.tools = [
            router.as_tool("route", "work", failure_error_function=None),
            workers[0].as_tool("east", "work", needs_approval=True, failure_error_function=None),
            workers[1].as_tool("west", "work", needs_approval=True, failure_error_function=None),
        ]
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        items = state.get_interruptions()
        assert {item.tool_name for item in items} == {"east", "west"}
        for item in items:
            if not partial or item.tool_name == "east":
                state.approve(item)
        if save:
            state = await RunState.from_string(root, state.to_string())
        done = await Runner.run(root, state, run_config=cfg)
        if partial:
            state = done.to_state()
            assert [item.tool_name for item in state.get_interruptions()] == ["west"]
            if save:
                state = await RunState.from_string(root, state.to_string())
            state.approve(state.get_interruptions()[0])
            done = await Runner.run(root, state, run_config=cfg)
        assert not done.interruptions
        assert [len(cast(ScriptedModel, w.model).calls) for w in workers] == [1, 1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("restore", [True, False])
    @pytest.mark.parametrize("mode", ["injected", "client", "refresh"])
    async def test_parent_grant_when_a_later_child_pauses(self, restore: bool, mode: str) -> None:
        events: list[str] = []

        @function_tool(needs_approval=True)
        def act() -> str:
            events.append("act")
            return "done"

        east, west = [
            SandboxAgent[Any](
                name="worker",
                default_manifest=Manifest(),
                capabilities=[Memory(read=None)],
                tools=[act],
                model=ScriptedModel(
                    [[get_function_tool_call("act", "{}", call_id=i)] for i in ("a", "b")]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        seed = _FakeSession(Manifest()).state
        sandbox = SandboxRunConfig(client=_ManifestSessionClient(), session_state=seed)
        delegated = RunConfig(tracing_disabled=True, sandbox=sandbox)
        last = False

        def enabled(_: RunContextWrapper[Any], owner: Agent[Any]) -> bool:
            if mode == "refresh" and last:
                sandbox.session_state = seed.model_copy(deep=True)
            return True

        root: Agent[Any] = Agent(
            name="root",
            tools=[
                east.as_tool(
                    "east",
                    "work",
                    needs_approval=True,
                    failure_error_function=None,
                    is_enabled=enabled,
                    run_config=delegated if mode == "refresh" else None,
                ),
                west.as_tool("west", "work"),
            ],
            model=ScriptedModel(
                [
                    [get_function_tool_call("east", '{"input":"go"}', call_id="first")],
                    [get_function_tool_call("east", '{"input":"go"}', call_id="second")],
                    [get_text_message("done")],
                ]
            ),
        )
        cfg = RunConfig(
            tracing_disabled=True,
            sandbox=SandboxRunConfig(session=scripted_sandbox_session())
            if mode == "injected"
            else sandbox
            if mode == "client"
            else None,
        )
        result = await Runner.run(root, "go", run_config=cfg)
        for index, expected in enumerate(["east", "act", "act"]):
            state = result.to_state()
            assert [i.tool_name for i in state.get_interruptions()] == [expected]
            state.approve(state.get_interruptions()[0], always_approve=index == 0)
            last = index == 2
            if restore and last:
                state = await RunState.from_string(root, state.to_string())
            result = await Runner.run(root, state, run_config=cfg)
        assert not result.interruptions
        assert events == ["act", "act"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("save", ["live", "approved", "unanswered"])
    @pytest.mark.parametrize("reuse_id", [False, True])
    @pytest.mark.parametrize("streamed", [False, True])
    async def test_nested_return_handoff_approval_belongs_to_the_child(
        self, save: str, reuse_id: bool, streamed: bool
    ) -> None:
        events: list[str] = []

        def worker(side: str) -> SandboxAgent[Any]:
            @function_tool
            def act() -> str:
                events.append(side)
                return side

            return SandboxAgent(
                name="worker",
                instructions=side,
                capabilities=[Memory(read=None)],
                tools=[act],
                model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="act")]]),
                tool_use_behavior="stop_on_first_tool",
            )

        root: Agent[Any] = Agent(
            name="root",
            model=ScriptedModel(
                [
                    [
                        get_function_tool_call(
                            name, '{"input":"go"}', call_id="delegation" if reuse_id else name
                        )
                    ]
                    for name in ["route", "east"]
                ]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        router: Agent[Any] = Agent(
            name="router",
            handoffs=[root],
            model=ScriptedModel([[get_handoff_tool_call(root, call_id="back")]]),
        )
        root.tools = [
            router.as_tool("route", "work", needs_approval=reuse_id, failure_error_function=None),
            worker("east").as_tool(
                "east", "work", needs_approval=True, failure_error_function=None
            ),
            worker("west").as_tool("west", "work"),
        ]
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        if reuse_id:
            assert [item.tool_name for item in state.get_interruptions()] == ["route"]
            state.approve(state.get_interruptions()[0])
            state = (await Runner.run(root, state, run_config=cfg)).to_state()
        assert [item.tool_name for item in state.get_interruptions()] == ["east"]
        if save == "approved":
            state.approve(state.get_interruptions()[0])
        if save != "live":
            state = await RunState.from_string(root, state.to_string())
        if save != "approved":
            state.approve(state.get_interruptions()[0])
        if streamed:
            stream = Runner.run_streamed(root, state, run_config=cfg)
            async for _ in stream.stream_events():
                pass
            assert not stream.interruptions
        else:
            result = await Runner.run(root, state, run_config=cfg)
            assert not result.interruptions
        assert events == ["east"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("streamed", [False, True])
    async def test_nested_gateway_keeps_its_tool_history(self, streamed: bool) -> None:
        @function_tool(needs_approval=True)
        def check() -> str:
            return "ok"

        worker = SandboxAgent[Any](name="worker", capabilities=[Memory(read=None)])
        wait: Agent[Any] = Agent(name="wait", tools=[check])

        def gate() -> Agent[Any]:
            return Agent(
                name="gate",
                hooks=AgentHooks(),
                tools=[worker.as_tool("worker", "work")],
                handoffs=[wait],
                model_settings=ModelSettings(tool_choice="required"),
                model=ScriptedModel(
                    [[get_handoff_tool_call(wait, call_id="out")], [get_text_message("done")]]
                ),
            )

        east, west = gate(), gate()
        wait.handoffs = [handoff(east, tool_name_override="back")]
        wait.model = ScriptedModel(
            [
                [get_function_tool_call("check", "{}", call_id="check")],
                [get_handoff_tool_call(east, "back", call_id="return")],
            ]
        )
        router: Agent[Any] = Agent(
            name="router",
            handoffs=[
                handoff(east, tool_name_override="east"),
                handoff(west, tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(east, "east", call_id="start")]]),
        )
        root: Agent[Any] = Agent(
            name="root",
            tools=[
                router.as_tool(
                    "route",
                    "work",
                    failure_error_function=None,
                    on_stream=(lambda _: None) if streamed else None,
                ),
                worker.clone().as_tool("other", "work"),
            ],
            model=ScriptedModel(
                [[get_function_tool_call("route", '{"input":"go"}', call_id="route")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        cfg = RunConfig(tracing_disabled=True)
        state = (await Runner.run(root, "start", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        wire = state.to_string()
        router.handoffs.reverse()
        done = await Runner.run(root, await RunState.from_string(root, wire), run_config=cfg)
        assert done.final_output == "done"
        assert isinstance(east.model, ScriptedModel)
        assert [request.model_settings.tool_choice for request in east.model.calls] == [
            "required",
            None,
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("streamed", [False, True])
    async def test_restored_nested_decision_keeps_guarded_response(self, streamed: bool) -> None:
        events: list[str] = []

        @function_tool
        def setup() -> str:
            events.append("setup")
            return "ready"

        @function_tool(needs_approval=True)
        def act() -> str:
            events.append("act")
            return "ok"

        def guard(_ctx: Any, _agent: Any, _out: Any) -> GuardrailFunctionOutput:
            events.append("guard")
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

        worker = SandboxAgent[Any](
            name="worker",
            capabilities=[Memory(read=None)],
            tools=[act],
            model=ScriptedModel([[get_function_tool_call("act", "{}", call_id="action")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        root: Agent[Any] = Agent(
            name="root",
            tools=[
                setup,
                worker.as_tool("east", "work", failure_error_function=None),
                worker.clone().as_tool("west", "work"),
            ],
            model=ScriptedModel(
                [
                    [get_function_tool_call("setup", "{}", call_id="setup")],
                    [get_function_tool_call("east", '{"input":"go"}', call_id="task")],
                    [get_text_message("done")],
                ]
            ),
            output_guardrails=[OutputGuardrail(guardrail_function=guard)],
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        snapshot = state.to_json()
        assert snapshot["current_response_generated_item_ownership"]["interruptions"] == [None]
        restored = await RunState.from_string(root, json.dumps(snapshot))
        restored.approve(restored.get_interruptions()[0])
        if streamed:
            stream = Runner.run_streamed(root, restored, run_config=cfg)
            async for _ in stream.stream_events():
                pass
            assert stream.final_output == "done"
        else:
            assert (await Runner.run(root, restored, run_config=cfg)).final_output == "done"
        assert events == ["setup", "act", "guard"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("saved", [False, True])
    async def test_routed_mcp_approval_executes_once(self, saved: bool) -> None:
        from .mcp.helpers import FakeMCPServer

        server = FakeMCPServer()
        server.add_tool("add", {"type": "object", "properties": {}})
        first = SandboxAgent[Any](
            name="worker",
            capabilities=[Memory(read=None)],
            mcp_servers=[server],
            mcp_config={"tool_needs_approval": True},
            model=ScriptedModel(
                [[get_function_tool_call("add", "{}", call_id="one")], [get_text_message("done")]]
            ),
        )
        second = SandboxAgent[Any](name="worker", capabilities=[Memory(read=None)])
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(first, tool_name_override="east"),
                handoff(second, tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(first, "east", call_id="go")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        if saved:
            state = await RunState.from_string(root, state.to_string())
        state.approve(state.get_interruptions()[0])
        done = await Runner.run(root, state, run_config=cfg)
        assert not done.interruptions
        assert len(server.tool_calls) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "when", ["during", "during_exact", "pending", "saved", "current", "state"]
    )
    async def test_late_memory_decision_stays_with_its_request(self, when: str) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=True)
        def check() -> str:
            calls.append("original")
            return "ok"

        async def decide(*args: Any) -> bool:
            if when.startswith("during"):
                result.context_wrapper.approve_tool(
                    result.interruptions[0], always_approve=when == "during"
                )
            return True

        @function_tool(name_override="check", needs_approval=decide)
        def replacement() -> str:
            calls.append("replacement")
            return "new"

        first, second = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None)],
                tools=[check],
                model=ScriptedModel(
                    [
                        [get_function_tool_call("check", "{}", call_id=i)]
                        for i in ("call", "next" if when == "during" else "call")
                    ]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(first, tool_name_override="east"),
                handoff(second, tool_name_override="west"),
            ],
            model=ScriptedModel(
                [[get_handoff_tool_call(first, "east", call_id=i)] for i in ("go", "again")]
            ),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        result = await Runner.run(
            root, await RunState.from_string(root, state.to_string()), run_config=cfg
        )
        first.tools = [replacement]
        wrapper = result.context_wrapper
        fresh = await Runner.run(root, result.to_input_list(), context=wrapper, run_config=cfg)
        assert not calls
        assert len(fresh.interruptions) == 1
        if when.startswith("during"):
            return
        if when == "state":
            pending = fresh.to_state()
            with pytest.raises(UserError, match="request issued by this run"):
                pending.approve(result.interruptions[0])
            pending.approve(pending.get_interruptions()[0])
            when = "current"
        else:
            wrapper.approve_tool((fresh if when == "current" else result).interruptions[0])
            pending = fresh.to_state()
        if when != "pending":
            pending = await RunState.from_string(root, pending.to_string())
        done = await Runner.run(root, pending, run_config=cfg)
        assert calls == (["replacement"] if when == "current" else [])
        assert len(done.interruptions) == (0 if when == "current" else 1)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stream", [True, False])
    @pytest.mark.parametrize("replace", [False, True])
    @pytest.mark.parametrize("delegate", [False, True])
    async def test_wrapper_grant_for_a_reissued_request(
        self, stream: bool, replace: bool, delegate: bool
    ) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=True)
        def act() -> str:
            calls.append("original")
            return "ok"

        @function_tool(needs_approval=True, name_override="act")
        def other() -> str:
            calls.append("replacement")
            return "new"

        @function_tool(needs_approval=True)
        def sibling() -> str:
            return "ok"

        args = '{"input":"go"}' if delegate else "{}"
        action: Any = act
        if delegate:
            act.needs_approval = False
            child: Agent[Any] = Agent(
                name="child",
                model=ScriptedModel(
                    [[get_function_tool_call("act", "{}", call_id=k)] for k in ("run1", "run2")]
                ),
                tools=[act],
                tool_use_behavior="stop_on_first_tool",
            )
            action = child.as_tool("act", "work", needs_approval=True, failure_error_function=None)
        first, second = [
            SandboxAgent[Any](
                name="worker",
                instructions=side,
                capabilities=[Memory(read=None)],
                tools=[action, sibling],
                model=ScriptedModel(
                    [
                        [
                            get_function_tool_call("act", args, call_id="one"),
                            get_function_tool_call("sibling", "{}", call_id="s"),
                        ],
                        [get_function_tool_call("act", args, call_id="two")],
                        [get_text_message("done")],
                    ]
                ),
            )
            for side in ("east", "west")
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(first, tool_name_override="east"),
                handoff(second, tool_name_override="west"),
            ],
            model=ScriptedModel(
                [[get_handoff_tool_call(first, "east", call_id=i)] for i in ("start", "again")]
            ),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(next(i for i in state.get_interruptions() if i.tool_name == "sibling"))
        restored = await RunState.from_string(root, state.to_string())
        result: Any
        if stream:
            result = Runner.run_streamed(root, restored, run_config=cfg)
            async for _ in result.stream_events():
                pass
        else:
            result = await Runner.run(root, restored, run_config=cfg)
        wrapper = result.context_wrapper
        if replace:
            first.tools = [other, sibling]
        wrapper.approve_tool(result.interruptions[0], always_approve=True)
        if replace:
            done = await Runner.run(root, "again", context=wrapper, run_config=cfg)
            assert [item.tool_name for item in done.interruptions] == ["act"]
            assert calls == []
        else:
            done = await Runner.run(root, result.to_state(), run_config=cfg)
            assert not done.interruptions
            assert calls == ["original", "original"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("saved", [True, False])
    async def test_unprotected_mixed_shell_grants_keep_the_released_format(
        self, saved: bool
    ) -> None:
        from agents.sandbox.capabilities import Shell
        from agents.sandbox.types import ExecResult

        def configure(tools: Any) -> None:
            tools.exec_command.needs_approval = True

        @function_tool(needs_approval=True)
        def check() -> str:
            return "ok"

        worker = SandboxAgent[Any](
            name="worker",
            tools=[check],
            capabilities=[Shell(configure_tools=configure)],
            model=ScriptedModel(
                [
                    [
                        get_function_tool_call("exec_command", '{"cmd":"pwd"}', call_id="task"),
                        get_function_tool_call("check", "{}", call_id="one"),
                    ],
                    [get_function_tool_call("check", "{}", call_id="two")],
                    [get_text_message("done")],
                ]
            ),
        )
        root: Agent[Any] = Agent(
            name="root",
            tools=[worker.as_tool("delegate", "work", failure_error_function=None)],
            model=ScriptedModel(
                [[get_function_tool_call("delegate", '{"input":"go"}', call_id="go")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        session = scripted_sandbox_session(
            [{"method": "exec", "result": ExecResult(stdout=b"ok", stderr=b"", exit_code=0)}]
        )
        cfg = RunConfig(tracing_disabled=True, sandbox=SandboxRunConfig(session=session))
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        for item in state.get_interruptions():
            state.approve(item, always_approve=True)
        snapshot = state.to_string()
        assert "memory_local_sources" not in snapshot
        assert "memory_builtin" not in snapshot
        if saved:
            state = await RunState.from_string(root, snapshot)
        result = await Runner.run(root, state, run_config=cfg)
        assert not result.interruptions
        assert result.final_output == "done"

    @pytest.mark.asyncio
    async def test_namespaced_public_copy_keeps_the_bare_capability_call(self) -> None:
        @function_tool(needs_approval=True)
        def check() -> str:
            return "ok"

        class Extra(Capability):
            type: str = "extra"

            def tools(self) -> list[Any]:
                return [check]

        first, second = [
            SandboxAgent[Any](
                name="worker",
                instructions=side,
                tools=tool_namespace(name="other", description="other", tools=[check]),
                capabilities=[Memory(read=None), Extra()],
                model=ScriptedModel([[get_function_tool_call("check", "{}", call_id="call")]]),
                tool_use_behavior="stop_on_first_tool",
            )
            for side in ("east", "west")
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(first, tool_name_override="east"),
                handoff(second, tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(first, "east", call_id="go")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "go", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0])
        restored = await RunState.from_string(root, state.to_string())
        done = await Runner.run(root, restored, run_config=cfg)
        assert done.final_output == "ok"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("convert", [False, True])
    @pytest.mark.parametrize("replay", [False, True])
    async def test_intervening_pause_cannot_adopt_a_replacement_handler(
        self, convert: bool, replay: bool
    ) -> None:
        from pydantic import TypeAdapter

        calls: list[str] = []

        @function_tool(needs_approval=True)
        def check() -> str:
            calls.append("original")
            return "ok"

        @function_tool(name_override="check", needs_approval=True)
        def other() -> str:
            calls.append("replacement")
            return "no"

        @function_tool(needs_approval=True)
        def pause() -> str:
            return "paused"

        first, second = [
            SandboxAgent[Any](
                name="worker",
                tools=[check],
                capabilities=[Memory(read=None)],
                model=ScriptedModel(
                    [
                        [get_function_tool_call("check", "{}", call_id=key)]
                        for key in ("first", "first" if replay else "second")
                    ]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            tools=[pause],
            handoffs=[
                handoff(first, tool_name_override="east"),
                handoff(second, tool_name_override="west"),
            ],
            model=ScriptedModel(
                [
                    [get_handoff_tool_call(first, "east", call_id="go")],
                    [get_function_tool_call("pause", "{}", call_id="pause")],
                    [get_handoff_tool_call(first, "east", call_id="back")],
                ]
            ),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        result = await Runner.run(root, "start", run_config=cfg)
        wrapper = result.context_wrapper
        wrapper.approve_tool(result.interruptions[0], always_approve=True)
        if convert:
            adapter = TypeAdapter(RunContextWrapper)
            wrapper = adapter.validate_json(adapter.dump_json(wrapper))
        first.tools = [other]
        state = (
            await Runner.run(root, result.to_input_list(), run_config=cfg, context=wrapper)
        ).to_state()
        state = await RunState.from_string(root, state.to_string())
        state.approve(state.get_interruptions()[0])
        done = await Runner.run(root, state, run_config=cfg)
        assert calls == []
        assert [i.tool_name for i in done.interruptions] == ["check"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize(
        "mode",
        [
            "same",
            "competing",
            "replacement",
            "before_save",
            "tool_start",
            "agent",
            "agent_before_save",
            "between_pauses",
            "same_twice",
            "reuse",
            "reuse_replacement",
            "reuse_tool_start",
            "renamed",
            "enablement",
        ],
    )
    async def test_memory_returning_worker_rechecks_grants_after_start_hooks(
        self, stream: bool, mode: str
    ) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=True)
        def check() -> str:
            calls.append("A")
            return "A"

        @function_tool(name_override="check", needs_approval=True)
        def other() -> str:
            calls.append("B")
            return "B"

        @function_tool(needs_approval=True)
        def pause() -> str:
            return "ok"

        arguments = "{}"
        if mode.startswith("agent"):

            def delegate(handler: FunctionTool) -> FunctionTool:
                worker: Agent[Any] = Agent(
                    name="delegate",
                    model=ScriptedModel([[get_function_tool_call("check", "{}", call_id="do")]]),
                    tools=[replace(handler, needs_approval=False)],
                    tool_use_behavior="stop_on_first_tool",
                )
                return worker.as_tool(
                    "check", "check", needs_approval=True, failure_error_function=None
                )

            check, other = delegate(check), delegate(other)
            arguments = '{"input":"work"}'

        wait: Agent[Any] = Agent(name="wait", tools=[pause])
        first: Agent[Any]
        second: Agent[Any]
        first, second = [
            SandboxAgent[Any](
                name="worker",
                tools=[check],
                capabilities=[Memory(read=None)],
                handoffs=[handoff(wait, tool_name_override="wait")],
                model=ScriptedModel(
                    [
                        [get_function_tool_call("check", arguments, call_id="first")],
                        [get_handoff_tool_call(wait, "wait", call_id="wait")],
                        [get_function_tool_call("check", arguments, call_id="last")],
                        [get_text_message("done")],
                    ]
                ),
            )
            for _ in range(2)
        ]
        if mode == "enablement":
            # An ordinary gateway can own a worker and its approvals. Unlike a
            # sandbox execution clone, its public tools can change during discovery.
            first, second = [
                Agent[Any](
                    name="gateway",
                    tools=source.tools,
                    model=source.model,
                    handoffs=[
                        *source.handoffs,
                        SandboxAgent(name="worker", capabilities=[Memory(read=None)]),
                    ],
                )
                for source in (first, second)
            ]
        if mode == "renamed":
            other.name = "alternate"
            first.tools.append(other)
        second.tools = []
        wait.handoffs = [handoff(first, tool_name_override="back")]
        reuse = mode.startswith("reuse")
        twice = mode in ("between_pauses", "same_twice")
        wait.model = ScriptedModel(
            [
                [get_function_tool_call("pause", "{}", call_id="pause")],
                *([[get_function_tool_call("pause", "{}", call_id="more")]] if twice else []),
                [get_text_message("finished")]
                if reuse
                else [get_handoff_tool_call(first, "back", call_id="back")],
            ]
        )
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(first, tool_name_override="east"),
                handoff(second, tool_name_override="west"),
            ],
            model=ScriptedModel(
                [[get_handoff_tool_call(first, "east", call_id=key)] for key in ("go", "go2")]
            ),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "start", run_config=cfg)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=True)
        state = (await Runner.run(root, state, run_config=cfg)).to_state()
        if mode.endswith("before_save"):
            first.tools = [other]
        state = await RunState.from_string(root, state.to_string())
        state.approve(state.get_interruptions()[0])

        class Install(RunHooks[Any]):
            async def on_agent_start(self, context: Any, agent: Agent[Any]) -> None:
                if agent is first and mode == "enablement":

                    async def enabled(ctx: Any, owner: Agent[Any]) -> bool:
                        owner.tools = [check]
                        return True

                    other.is_enabled = enabled
                    first.tools = [other]
                if agent is first and mode in ("agent", "competing", "replacement"):
                    check.is_enabled = False
                    first.tools = [check, other] if mode == "competing" else [other]

            async def on_llm_start(
                self,
                context: Any,
                agent: Agent[Any],
                system_prompt: str | None,
                input_items: list[Any],
            ) -> None:
                if mode == "renamed" and agent is first:
                    check.name, other.name = other.name, check.name

            async def on_tool_start(self, context: Any, agent: Agent[Any], tool: Tool) -> None:
                if (
                    agent is first
                    and mode.endswith("tool_start")
                    and isinstance(tool, FunctionTool)
                ):
                    tool.on_invoke_tool = other.on_invoke_tool

        fresh_context: RunContextWrapper[Any] | None = None
        if reuse:
            result = await Runner.run(root, state, run_config=cfg)
            fresh_context = result.context_wrapper
            if mode == "reuse_replacement":
                first.tools = [other]

        async def resume() -> RunState[Any, Any]:
            run_input: str | RunState[Any, Any] = "again" if reuse else state
            if stream:
                streamed = Runner.run_streamed(
                    root, run_input, context=fresh_context, run_config=cfg, hooks=Install()
                )
                async for _ in streamed.stream_events():
                    pass
                return streamed.to_state()
            else:
                return (
                    await Runner.run(
                        root, run_input, context=fresh_context, run_config=cfg, hooks=Install()
                    )
                ).to_state()

        if twice:
            if mode == "between_pauses":
                first.tools = [other]
            state = await resume()
            assert state.get_interruptions()[0].tool_name == "pause"
            state.approve(state.get_interruptions()[0])

        if mode in ("tool_start", "renamed", "reuse_tool_start"):
            with pytest.raises(UserError, match="handler changed"):
                await resume()
            assert calls == ["A"]
            return
        pending_names = [item.tool_name for item in (await resume()).get_interruptions()]
        unchanged = mode in ("same", "same_twice", "reuse")
        assert calls == (["A", "A"] if unchanged else ["A"])
        assert pending_names == ([] if unchanged else ["check"])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stream", [False, True])
    async def test_memory_routes_introduced_after_session_allocation(self, stream: bool) -> None:
        @function_tool(needs_approval=True)
        def check() -> str:
            raise AssertionError("approval transferred")

        first, second = [
            SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks(),
                tools=[check],
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_function_tool_call("check", "{}", call_id="act")]]),
            )
            for _ in range(2)
        ]
        root: Agent[Any] = Agent(
            name="root",
            model=ScriptedModel([[get_handoff_tool_call(first, call_id="go")]]),
            handoffs=[first],
        )

        class Install(RunHooks[Any]):
            async def on_agent_start(self, context: Any, agent: Agent[Any]) -> None:
                if agent is root:
                    agent.tools = [second.as_tool("other", "Execute")]

        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        if stream:
            streamed = Runner.run_streamed(root, "go", run_config=cfg, hooks=Install())
            async for _ in streamed.stream_events():
                pass
            state = streamed.to_state()
        else:
            state = (await Runner.run(root, "go", run_config=cfg, hooks=Install())).to_state()
        state.approve(state.get_interruptions()[0])
        root.handoffs = [second]
        root.tools = [first.as_tool("other", "Execute")]
        with pytest.raises(UserError, match="memory"):
            state.to_string()
        with pytest.raises(UserError, match="memory"):
            await Runner.run(root, state, run_config=cfg)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("swap", ["none", "after", "during"])
    @pytest.mark.parametrize("nested", [False, True])
    async def test_memory_approval_tracks_function_installed_by_start_hook(
        self, stream: bool, swap: str, nested: bool
    ) -> None:
        calls: list[str] = []
        enabled = False

        def enabled_check(ctx: Any, agent: Agent[Any]) -> bool:
            if swap == "during":
                agent.tools = []
            return True

        @function_tool(needs_approval=True, is_enabled=enabled_check)
        def check() -> str:
            calls.append("original")
            return "ok"

        @function_tool(name_override="check", needs_approval=True, is_enabled=lambda *_: enabled)
        def alternate() -> str:
            calls.append("alternate")
            return "unexpected"

        class Extra(Capability):
            type: str = "extra"

            def tools(self) -> list[Tool]:
                return [alternate]

        first, second = [
            SandboxAgent[Any](
                name="worker",
                capabilities=[Memory(read=None), Extra()]
                if swap != "none"
                else [Memory(read=None)],
                model=ScriptedModel([[get_function_tool_call("check", "{}", call_id="pending")]]),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]

        class Install(RunHooks[Any]):
            async def on_agent_start(self, context: Any, agent: Agent[Any]) -> None:
                if agent is first and not enabled:
                    agent.tools = [check]

        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(first, tool_name_override="first"),
                handoff(second, tool_name_override="second"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(first, "first", call_id="start")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        if nested:
            root = Agent(
                name="root",
                tools=[
                    first.as_tool("east", "work", hooks=Install(), failure_error_function=None),
                    second.as_tool("west", "work"),
                ],
                model=ScriptedModel(
                    [[get_function_tool_call("east", '{"input":"work"}', call_id="delegate")]]
                ),
                tool_use_behavior="stop_on_first_tool",
            )
        if stream:
            streamed = Runner.run_streamed(root, "go", run_config=cfg, hooks=Install())
            async for _ in streamed.stream_events():
                pass
            state = streamed.to_state()
        else:
            state = (await Runner.run(root, "go", run_config=cfg, hooks=Install())).to_state()
        state.approve(state.get_interruptions()[0])
        if swap != "none":
            if swap == "after":
                first.tools = []
            else:
                assert first.tools == []
            enabled = True
            with pytest.raises(UserError, match="different local"):
                state.to_string()
            with pytest.raises(UserError, match="different local"):
                await Runner.run(root, state, run_config=cfg)
            assert not calls
        else:
            restored = await RunState.from_string(root, state.to_string())
            await Runner.run(root, restored, run_config=cfg)
            assert calls == ["original"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mode",
        [
            "saved",
            "fresh",
            "pause",
            "sibling",
            "stream",
            "reenable",
            "reenable_alias",
            "replace_save",
            "replace_pause",
            "replace_stream",
        ],
    )
    async def test_unresolved_memory_handler_cannot_become_a_capability(self, mode: str) -> None:
        active = "declared"
        calls: list[str] = []

        def handler(label: str) -> FunctionTool:
            @function_tool(needs_approval=True, is_enabled=lambda _ctx, _agent: active == label)
            def check() -> str:
                calls.append(label)
                return label

            return check

        class Extra(Capability):
            type: str = "extra"

            def tools(self) -> list[Tool]:
                return [handler("capability")]

        @function_tool(needs_approval=True)
        def sibling() -> str:
            return "ok"

        has_sibling = mode in ("sibling", "stream")
        actions = [get_function_tool_call("check", "{}", call_id="check")]
        if has_sibling:
            actions.append(get_function_tool_call("sibling", "{}", call_id="second"))
        east, west = [
            SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks(),
                tools=[handler("declared"), sibling],
                capabilities=[Memory(read=None), Extra()],
                model=ScriptedModel([actions, [get_text_message("done")]]),
            )
            for _ in range(2)
        ]
        if mode == "reenable_alias":
            east.tools.append(Agent(name="other").as_tool("check", "alternate", is_enabled=False))
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(east, tool_name_override="east"),
                handoff(west, tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(east, "east", call_id="go")]]),
        )
        cfg = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "work", run_config=cfg)).to_state()
        if has_sibling:
            state.approve(state.get_interruptions()[1])
        if mode == "saved":
            state.approve(state.get_interruptions()[0])
        saved = state.to_string()
        active = "none"
        restored = await RunState.from_string(root, saved)
        if mode.startswith("replace_"):
            east.tools = [handler("replacement"), sibling]
            if mode == "replace_save":
                restored.approve(restored.get_interruptions()[0])
                with pytest.raises(UserError, match="different local"):
                    restored.to_string()
            elif mode == "replace_pause":
                with pytest.raises(UserError, match="different local"):
                    await Runner.run(root, restored, run_config=cfg)
            else:
                with pytest.raises(UserError, match="different local"):
                    streamed = Runner.run_streamed(root, restored, run_config=cfg)
                    async for _ in streamed.stream_events():
                        pass
            assert not calls
            return
        if mode == "stream":
            streamed = Runner.run_streamed(root, restored, run_config=cfg)
            async for _ in streamed.stream_events():
                pass
            restored = streamed.to_state()
        elif mode in ("pause", "sibling"):
            restored = (await Runner.run(root, restored, run_config=cfg)).to_state()
        assert [item.tool_name for item in restored.get_interruptions()] == ["check"]
        if mode != "saved":
            restored.approve(restored.get_interruptions()[0])
        if mode in ("reenable", "reenable_alias"):
            active = "declared"
            restored.to_string()
            await Runner.run(root, restored, run_config=cfg)
            assert calls == ["declared"]
            return
        east.tools = [sibling]
        active = "capability"
        for candidate in (restored, await RunState.from_string(root, restored.to_string())):
            with pytest.raises(UserError, match="different local"):
                await Runner.run(root, candidate, run_config=cfg)
            assert not calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["shell", "custom", "public"])
    @pytest.mark.parametrize("approval", ["live", "saved", "loaded"])
    @pytest.mark.parametrize("alias", [True, False])
    async def test_memory_worker_rebuilds_a_unique_session_tool(
        self, kind: str, approval: str, alias: bool
    ) -> None:
        from agents.sandbox.capabilities import Shell
        from agents.sandbox.types import ExecResult

        shell = kind == "shell"
        name = "exec_command" if shell else "check"
        calls: list[str] = []

        @function_tool(name_override="check", needs_approval=True)
        def declared() -> str:
            calls.append("declared")
            return "ok"

        class Disabled(Capability):
            type: str = "disabled"

            def tools(self) -> list[Tool]:
                @function_tool(name_override=name, needs_approval=True, is_enabled=False)
                def other() -> str:
                    calls.append("other")
                    return "wrong"

                return [other]

        class Extra(Capability):
            type: str = "extra"

            def tools(self) -> list[Tool]:
                @function_tool(needs_approval=True)
                def check() -> str:
                    calls.append("custom")
                    return "ok"

                return [check]

        def configure(tools: Any) -> None:
            tools.exec_command.needs_approval = True

        call = get_function_tool_call(name, '{"cmd":"pwd"}' if shell else "{}", call_id="act")
        east, west = [
            SandboxAgent[Any](
                name="worker",
                instructions=side,
                model=ScriptedModel([[call]]),
                tools=[declared] if kind == "public" else [],
                capabilities=[
                    Memory(read=None),
                    *(
                        [Shell(configure_tools=configure)]
                        if shell
                        else [Extra()]
                        if kind == "custom"
                        else []
                    ),
                    *([Disabled()] if alias else []),
                ],
                tool_use_behavior="stop_on_first_tool",
            )
            for side in ("east", "west")
        ]
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(east, tool_name_override="east"),
                handoff(west, tool_name_override="west"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(east, "east", call_id="go")]]),
        )
        session = scripted_sandbox_session(
            [{"method": "exec", "result": ExecResult(stdout=b"ok", stderr=b"", exit_code=0)}]
            if shell
            else []
        )
        cfg = RunConfig(tracing_disabled=True, sandbox=SandboxRunConfig(session=session))
        state = (await Runner.run(root, "work", run_config=cfg)).to_state()
        if approval == "loaded":
            state = await RunState.from_string(root, state.to_string())
        state.approve(state.get_interruptions()[0])
        if approval == "saved":
            state = await RunState.from_string(root, state.to_string())
        done = await Runner.run(root, state, run_config=cfg)
        assert not done.interruptions and "ok" in str(done.final_output)
        assert calls == ([] if shell else ["declared" if kind == "public" else "custom"])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("capability", [False, True])
    async def test_nested_memory_grant_cannot_move_to_replacement(self, capability: bool) -> None:
        calls: list[str] = []

        @function_tool(needs_approval=True)
        def check() -> str:
            calls.append("A")
            return "A"

        @function_tool(name_override="check", needs_approval=True)
        def replacement() -> str:
            calls.append("B")
            return "B"

        class Extra(Capability):
            type: str = "extra"

            def tools(self) -> list[Tool]:
                return [check]

        workers = [
            SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks(),
                capabilities=[Memory(read=None), Extra()] if capability else [Memory(read=None)],
                tools=[replace(replacement, is_enabled=False)] if capability else [check],
                model=ScriptedModel([[get_function_tool_call("check", "{}", call_id="check")]]),
                tool_use_behavior="stop_on_first_tool",
            )
            for _ in range(2)
        ]
        config = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        root: Agent[Any] = Agent(
            name="root",
            tools=[
                worker.as_tool(side, "work", run_config=config, failure_error_function=None)
                for side, worker in zip(("east", "west"), workers, strict=True)
            ],
            model=ScriptedModel(
                [[get_function_tool_call("east", '{"input":"go"}', call_id="work")]]
            ),
            tool_use_behavior="stop_on_first_tool",
        )
        state = (
            await Runner.run(root, "start", run_config=RunConfig(tracing_disabled=True))
        ).to_state()
        state.approve(state.get_interruptions()[0])
        if not capability:
            workers[0].tools = [replacement]
        with pytest.raises(UserError, match="different local"):
            state.to_string()
        if not capability:
            with pytest.raises(UserError, match="different local"):
                await Runner.run(root, state, run_config=RunConfig(tracing_disabled=True))
        assert not calls

    @pytest.mark.asyncio
    async def test_restored_grant_remains_scoped_across_another_interruption(self) -> None:
        alternate = False
        calls: list[str] = []

        @function_tool(needs_approval=True, is_enabled=lambda _ctx, _agent: not alternate)
        def check() -> str:
            calls.append("original")
            return "ok"

        @function_tool(
            name_override="check", needs_approval=True, is_enabled=lambda _ctx, _agent: alternate
        )
        def other() -> str:
            calls.append("other")
            return "wrong"

        @function_tool(needs_approval=True)
        def pause() -> str:
            return "ok"

        class Extra(Capability):
            type: str = "extra"

            def tools(self) -> list[Tool]:
                return [other]

        wait: Agent[Any] = Agent(name="wait", tools=[pause])

        def worker() -> SandboxAgent[Any]:
            return SandboxAgent(
                name="worker",
                tools=[check],
                capabilities=[Memory(read=None), Extra()],
                handoffs=[handoff(wait, tool_name_override="wait")],
                model=ScriptedModel(
                    [
                        [get_function_tool_call("check", "{}", call_id="first")],
                        [get_handoff_tool_call(wait, "wait", call_id="wait")],
                        [get_function_tool_call("check", "{}", call_id="last")],
                        [get_text_message("done")],
                    ]
                ),
            )

        a, b = worker(), worker()
        wait.handoffs = [handoff(a, tool_name_override="back")]
        wait.model = ScriptedModel(
            [
                [get_function_tool_call("pause", "{}", call_id="pause1")],
                [get_function_tool_call("pause", "{}", call_id="pause2")],
                [get_handoff_tool_call(a, "back", call_id="back")],
            ]
        )
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[handoff(a, tool_name_override="east"), handoff(b, tool_name_override="west")],
            model=ScriptedModel([[get_handoff_tool_call(a, "east", call_id="go")]]),
        )
        config = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        state = (await Runner.run(root, "start", run_config=config)).to_state()
        state.approve(state.get_interruptions()[0], always_approve=True)
        state = (await Runner.run(root, state, run_config=config)).to_state()
        alternate = True
        state = await RunState.from_string(root, state.to_string())
        for _ in range(2):
            assert state.get_interruptions()[0].tool_name == "pause"
            state.approve(state.get_interruptions()[0])
            state = (await Runner.run(root, state, run_config=config)).to_state()
        assert calls == ["original"]
        assert state.get_interruptions()[0].tool_name == "check"

    @pytest.mark.asyncio
    async def test_unrelated_local_tool_names_do_not_block_a_memory_graph_save(self) -> None:
        @function_tool(needs_approval=True)
        def check() -> str:
            return "ok"

        @function_tool(name_override="check", is_enabled=False)
        def disabled() -> str:
            raise AssertionError

        root: Agent[Any] = Agent(
            name="root",
            tools=[check, disabled],
            tool_use_behavior="stop_on_first_tool",
            handoffs=[
                handoff(
                    SandboxAgent[Any](name="worker", capabilities=[Memory(read=None)]),
                    tool_name_override=side,
                )
                for side in ("east", "west")
            ],
            model=ScriptedModel([[get_function_tool_call("check", "{}", call_id="check")]]),
        )
        config = RunConfig(tracing_disabled=True)
        result = await Runner.run(root, "start", run_config=config)
        state = result.to_state()
        state.approve(result.interruptions[0])
        restored = await RunState.from_string(root, state.to_string())
        assert (await Runner.run(root, restored, run_config=config)).final_output == "ok"

    @pytest.mark.asyncio
    async def test_newly_routed_approval_cannot_grant_a_shared_alias_to_another_worker(
        self,
    ) -> None:
        calls: list[str] = []
        enabled = "A"

        def worker(label: str) -> SandboxAgent[Any]:
            @function_tool
            def act() -> str:
                calls.append(label)
                return label

            return SandboxAgent(
                name="worker",
                capabilities=[Memory(read=None)],
                tools=[act],
                model=ScriptedModel([[get_function_tool_call("act", "{}", call_id=label)]]),
                tool_use_behavior="stop_on_first_tool",
            )

        a, b = worker("A"), worker("B")

        @function_tool(needs_approval=True)
        def check() -> str:
            return "ok"

        def gateway() -> Agent[Any]:
            return Agent(
                name="gateway",
                tools=[
                    check,
                    a.as_tool(
                        "delegate",
                        "A",
                        needs_approval=True,
                        is_enabled=lambda _ctx, _agent: enabled == "A",
                    ),
                    b.as_tool(
                        "delegate",
                        "B",
                        needs_approval=True,
                        is_enabled=lambda _ctx, _agent: enabled == "B",
                    ),
                    b.as_tool("extra", "extra", is_enabled=False),
                ],
                model=ScriptedModel(
                    [
                        [get_function_tool_call("delegate", '{"input":"work"}', call_id="first")],
                        [get_function_tool_call("check", "{}", call_id="pause")],
                        [get_function_tool_call("delegate", '{"input":"work"}', call_id="second")],
                        [get_text_message("done")],
                    ]
                ),
            )

        west, east = gateway(), gateway()
        root: Agent[Any] = Agent(
            name="root",
            handoffs=[
                handoff(west, tool_name_override="west"),
                handoff(east, tool_name_override="east"),
            ],
            model=ScriptedModel([[get_handoff_tool_call(west, "west", call_id="go")]]),
        )
        config = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        first = await Runner.run(root, "go", run_config=config)
        state = first.to_state()
        state.approve(first.interruptions[0], always_approve=True)
        pending = await Runner.run(root, state, run_config=config)
        state = pending.to_state()
        state.approve(pending.interruptions[0])
        saved = state.to_string()
        root.handoffs.reverse()
        enabled = "B"
        restored = await RunState.from_string(root, saved)
        result = await Runner.run(root, restored, run_config=config)
        assert calls == ["A"]
        assert [item.tool_name for item in result.interruptions] == ["delegate"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("completed", [True, False])
    async def test_restore_with_missing_tool_in_memory_graph(self, completed: bool) -> None:
        calls: list[str] = []
        active = "A" if completed else "local"

        @function_tool(needs_approval=True, is_enabled=lambda _ctx, _agent: active == "local")
        def delegate(input: str) -> str:
            calls.append("local")
            return input

        def worker(label: str) -> SandboxAgent[Any]:
            @function_tool
            def act() -> str:
                calls.append(label)
                return label

            return SandboxAgent(
                name="worker",
                tools=[act],
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_function_tool_call("act", "{}", call_id=label)]]),
                tool_use_behavior="stop_on_first_tool",
            )

        actions = [get_function_tool_call("delegate", '{"input":"work"}', call_id="delegate")]
        if completed:
            actions.append(get_function_tool_call("second", '{"input":"work"}', call_id="second"))
        root: Agent[Any] = Agent(
            name="root",
            tools=[
                delegate,
                worker("A").as_tool(
                    "delegate",
                    "A",
                    needs_approval=not completed,
                    is_enabled=lambda _ctx, _agent: active == "A",
                ),
                worker("B").as_tool("second", "B", needs_approval=True),
            ],
            model=ScriptedModel([actions, [get_text_message("done")]]),
        )
        config = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        paused = await Runner.run(root, "go", run_config=config)
        state = paused.to_state()
        state.approve(paused.interruptions[0])
        saved = state.to_string()
        active = "off"
        restored = await RunState.from_string(root, saved)
        if completed:
            result = await Runner.run(root, restored, run_config=config)
            assert result.final_output == "done"
            assert calls == ["A", "B"]
        else:
            active = "A"
            with pytest.raises(UserError, match="different agent tool target"):
                await Runner.run(root, restored, run_config=config)
            assert not calls

    @pytest.mark.asyncio
    async def test_sandbox_peer_of_memory_dispatcher_keeps_its_session(self) -> None:
        @function_tool(needs_approval=True)
        def check() -> str:
            return "done"

        a, b = [
            SandboxAgent[Any](name="worker", capabilities=[Memory(read=None)]) for _ in range(2)
        ]
        parent: Agent[Any] = Agent(
            name="gateway",
            handoffs=[handoff(a, tool_name_override="to_a"), handoff(b, tool_name_override="to_b")],
        )
        other: SandboxAgent[Any] = SandboxAgent(
            name="gateway",
            default_manifest=Manifest(),
            model=ScriptedModel([[get_function_tool_call("check", "{}", call_id="check")]]),
            tools=[check],
            tool_use_behavior="stop_on_first_tool",
        )
        root: Agent[Any] = Agent(
            name="root",
            model=ScriptedModel([[get_handoff_tool_call(other, "to_other", call_id="go")]]),
            handoffs=[
                handoff(parent, tool_name_override="to_parent"),
                handoff(other, tool_name_override="to_other"),
            ],
        )
        config = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(client=_ManifestSessionClient())
        )
        result = await Runner.run(root, "go", run_config=config)
        state = result.to_state()
        state.approve(result.interruptions[0])
        saved = state.to_string()
        root.handoffs.reverse()
        restored = await RunState.from_string(root, saved)
        assert (await Runner.run(root, restored, run_config=config)).final_output == "done"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("hooked", [False, True])
    async def test_memory_ambiguous_nested_approval_cannot_be_dropped(self, hooked: bool) -> None:
        @function_tool(needs_approval=True)
        def check() -> str:
            return "done"

        first, second = [
            SandboxAgent[Any](
                name="worker",
                hooks=AgentHooks() if hooked else None,
                tools=[check],
                capabilities=[Memory(read=None)],
                model=ScriptedModel([[get_function_tool_call("check", "{}", call_id="act")]]),
            )
            for _ in range(2)
        ]
        child: Agent[Any] = Agent(
            name="dispatcher",
            handoffs=[
                handoff(first, tool_name_override="route"),
                handoff(second, tool_name_override="route", is_enabled=lambda _ctx, _agent: False),
            ],
            model=ScriptedModel([[get_handoff_tool_call(first, "route", call_id="go")]]),
        )
        # The extra handoff disambiguates the outer graph but is not part of the child.
        root: Agent[Any] = Agent(
            name="root",
            tools=[child.as_tool("delegate", "Work")],
            handoffs=[handoff(second, tool_name_override="extra")],
            model=ScriptedModel(
                [[get_function_tool_call("delegate", '{"input":"work"}', call_id="delegate")]]
            ),
        )
        config = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        paused = await Runner.run(root, "go", run_config=config)
        assert len(paused.interruptions) == 1
        with pytest.raises(UserError, match="unique agent names"):
            paused.to_state().to_string()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stream", [False, True])
    async def test_memory_approval_only_resumes_the_owning_workspace(self, stream: bool) -> None:
        resumed: list[str] = []
        calls: list[str] = []

        class Client(_ManifestSessionClient):
            async def resume(self, state: SandboxSessionState) -> SandboxSession:
                assert state.snapshot is not None
                resumed.append(str(state.snapshot.id))
                return await super().resume(state)

        def worker(label: str, model: ScriptedModel) -> SandboxAgent[Any]:
            async def pause(*args: Any) -> bool:
                # The session was already acquired. Teardown must still save it.
                sandbox.client = None
                return True

            @function_tool(needs_approval=pause)
            def check() -> str:
                calls.append(label)
                return label

            return SandboxAgent(
                name="worker",
                default_manifest=Manifest(),
                model=model,
                capabilities=[
                    Memory(
                        read=None,
                        generate=MemoryGenerateConfig(
                            phase_one_model=ScriptedModel(), phase_two_model=ScriptedModel()
                        ),
                    )
                ],
                tools=[check],
                tool_use_behavior="stop_on_first_tool",
            )

        second = worker(
            "B", ScriptedModel([[get_function_tool_call("check", "{}", call_id="actB")]])
        )
        first = worker("A", ScriptedModel([[get_handoff_tool_call(second, "next", call_id="goB")]]))
        first.handoffs = [handoff(second, tool_name_override="next")]
        second.handoffs = [handoff(first, tool_name_override="next")]
        root: Agent[Any] = Agent(
            name="root",
            model=ScriptedModel([[get_handoff_tool_call(first, "via_a", call_id="goA")]]),
            handoffs=[
                handoff(first, tool_name_override="via_a"),
                handoff(second, tool_name_override="via_b"),
            ],
        )
        client = Client()
        sandbox = SandboxRunConfig(client=client)
        config = RunConfig(tracing_disabled=True, sandbox=sandbox)
        if stream:
            streamed = Runner.run_streamed(root, "go", run_config=config)
            async for _ in streamed.stream_events():
                pass
            state = streamed.to_state()
        else:
            state = (await Runner.run(root, "go", run_config=config)).to_state()
        sandbox.client = client
        approval = state.get_interruptions()[0]
        pending = json.loads(state.to_string())
        owner = pending["current_step"]["data"]["interruptions"][0]["agent"]
        (sibling,) = set(pending["memory_agent_identities_v1"]["keys"]) - {owner["identity"]}
        owner["identity"] = sibling
        with pytest.raises(UserError, match="original SDK"):
            await RunState.from_json(root, pending)

        # Legacy exact-call decisions are still consumed by the approval lookup.
        undecided = json.loads(state.to_string())
        state.approve(approval)
        grant = state.to_json()["context"]["function_tool_approvals"][0]
        undecided["context"]["approvals"] = {"check": grant["decision"]}
        with pytest.raises(UserError, match="original SDK"):
            await RunState.from_json(root, undecided)

        state.approve(approval, always_approve=True)
        saved = state.to_string()
        sandbox = json.loads(saved)["sandbox"]
        key = sandbox["current_agent_key"]
        entries = sandbox["sessions_by_agent"]
        (other,) = set(entries) - {key}
        snapshot = entries[key]["session_state"]["snapshot"]["id"]
        assert snapshot != entries[other]["session_state"]["snapshot"]["id"]
        for problem in ("name", "swap", "payload", "missing", "sibling grant", "wrong call"):
            invalid = json.loads(saved)
            sessions = invalid["sandbox"]["sessions_by_agent"]
            if problem == "name":
                del sessions[key]["agent_name"]
            elif problem == "swap":
                sessions[key], sessions[other] = sessions[other], sessions[key]
            elif problem == "payload":
                sessions[key]["session_state"] = sessions[other]["session_state"]
            elif problem == "missing":
                del sessions[other]
            else:
                grant = invalid["context"]["function_tool_approvals"][0]
                if problem == "sibling grant":
                    grant["agent"]["identity"] = other
                else:
                    grant["decision"]["approved"] = ["other"]
            with pytest.raises(UserError, match="original SDK"):
                await RunState.from_json(root, invalid)
        assert resumed == calls == []

        # The live state already owns the sessions, even before a JSON round trip.
        original = root.handoffs
        root.handoffs = [
            handoff(first, tool_name_override="via_b"),
            handoff(second, tool_name_override="via_a"),
        ]
        with pytest.raises(UserError, match="original SDK"):
            state.to_string()
        with pytest.raises(UserError, match="original SDK"):
            await Runner.run(root, state, run_config=config)
        assert resumed == calls == []
        root.handoffs = original
        root.handoffs.reverse()
        entered, release = asyncio.Event(), asyncio.Event()

        async def gate(ctx: RunContextWrapper[Any], agent: Agent[Any]) -> bool:
            entered.set()
            await release.wait()
            return True

        tool = second.tools[0]
        assert isinstance(tool, FunctionTool)
        tool.is_enabled = gate
        payload = json.loads(saved)
        pending_restore = asyncio.create_task(RunState.from_json(root, payload))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            # Mutate the caller's JSON during discovery and after restore.
            if stream:
                release.set()
                await pending_restore
            sessions = payload["sandbox"]["sessions_by_agent"]
            sessions[key]["session_state"] = sessions[other]["session_state"]
        finally:
            release.set()
        restored = await pending_restore
        await Runner.run(root, restored, run_config=config)
        assert resumed == [snapshot]
        assert calls == ["B"]

    @pytest.mark.parametrize("disabled_alias", [True, False])
    @pytest.mark.parametrize("same_models", [True, False])
    @pytest.mark.asyncio
    async def test_memory_default_upgrade_preserves_pending_approval_owner(
        self, same_models: bool, disabled_alias: bool
    ) -> None:
        calls: list[str] = []

        def worker(label: str, config: MemoryGenerateConfig) -> SandboxAgent[Any]:
            @function_tool(needs_approval=True)
            def check() -> str:
                calls.append(label)
                return label

            return SandboxAgent(
                name="worker",
                instructions=label if disabled_alias else None,
                model=ScriptedModel([[get_function_tool_call("check", "{}", call_id="check")]]),
                capabilities=[Memory(read=None, generate=config)],
                tools=[check],
                tool_use_behavior="stop_on_first_tool",
            )

        def graph(defaults: MemoryGenerateConfig) -> Agent[Any]:
            first = worker("A", defaults)
            second = worker(
                "B",
                MemoryGenerateConfig()
                if same_models
                else MemoryGenerateConfig(phase_one_model="gpt-5.5", phase_two_model="gpt-5.5"),
            )
            return Agent(
                name="root",
                handoffs=[
                    handoff(first, tool_name_override="via_a"),
                    handoff(second, tool_name_override="via_b"),
                    *(
                        [
                            handoff(second, tool_name_override="via_a", is_enabled=False),
                            handoff(first, tool_name_override="via_b", is_enabled=False),
                        ]
                        if disabled_alias
                        else []
                    ),
                ],
                model=ScriptedModel([[get_handoff_tool_call(second, override_name="via_b")]]),
            )

        original = Memory(read=None)
        assert original.generate is not None
        config = RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=scripted_sandbox_session())
        )
        paused = await Runner.run(graph(original.generate), "start", run_config=config)
        state = paused.to_state()
        state.approve(paused.interruptions[0], always_approve=True)
        snapshot = state.to_string()
        saved = json.loads(snapshot)
        assert saved["$schemaVersion"] == "1.27"
        assert "via_b" in saved["current_agent"]["identity"]

        copied = Memory.model_validate_json(original.model_dump_json(round_trip=True))
        assert copied.generate is not None
        current = graph(copied.generate)
        if disabled_alias:
            # Swapping enabled aliases must not move the pending action to A.
            for route in current.handoffs:
                assert isinstance(route, Handoff)
                route.is_enabled = not route.is_enabled
        current.handoffs.reverse()
        missing_owner = json.loads(snapshot)
        missing_owner["context"]["function_tool_approvals"][0]["agent"].pop("identity")
        with pytest.raises(UserError, match="original SDK"):
            await RunState.from_json(current, missing_owner)
        conflicting_owner = json.loads(snapshot)
        conflicting_owner["context"]["function_tool_approvals"][0]["agent"]["identity"] = "root"
        with pytest.raises(UserError, match="original SDK"):
            await RunState.from_json(current, conflicting_owner)
        saved["current_agent"].pop("identity")
        with pytest.raises(UserError, match="original SDK"):
            await RunState.from_json(current, saved)
        del saved["memory_agent_identities_v1"]
        del saved["mcp_approval_agents"]
        saved["$schemaVersion"] = "1.26"
        saved["current_agent"]["identity"] = "worker#2"
        with pytest.raises(UserError, match="original SDK"):
            await RunState.from_string(current, json.dumps(saved))
        assert calls == []

        restored = await RunState.from_string(current, snapshot)
        await Runner.run(current, restored, run_config=config)
        assert calls == ["B"]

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
