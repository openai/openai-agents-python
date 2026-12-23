from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, cast

import pytest

from agents import (
    Agent,
    ApplyPatchTool,
    ModelBehaviorError,
    RunConfig,
    RunHooks,
    Runner,
    RunState,
    ShellTool,
    UserError,
)
from agents.testing import ScriptedModel, assistant_message
from agents.tool import ShellToolLocalEnvironment

from .test_apply_patch_tool import RecordingEditor
from .utils.hitl import make_apply_patch_dict, make_shell_call


def _executor(log: list[str], label: str) -> Callable[[Any], str]:
    def execute(request: Any) -> str:
        log.append(label)
        return "ok"

    return execute


@pytest.mark.parametrize("kind", ["shell", "patch"])
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "change",
    ["removed", "replaced", "handler", "policy", "callback", "name", "callers", "shadowed"],
)
@pytest.mark.asyncio
async def test_changed_live_native_binding_blocks_and_preserves_retry(
    kind: str, streamed: bool, change: str
) -> None:
    executed: list[str] = []
    editor = RecordingEditor()

    def executor(request: Any) -> str:
        executed.append("old")
        return "ok"

    tool: Any = (
        ShellTool(executor=executor, name="terminal", needs_approval=True)
        if kind == "shell"
        else ApplyPatchTool(editor=editor, name="patcher", needs_approval=True)
    )
    call = make_shell_call("native") if kind == "shell" else make_apply_patch_dict("native")
    model = ScriptedModel(steps=[[call], [assistant_message("done")]])
    agent = Agent(name="native", tools=[tool], model=model)
    config = RunConfig(tracing_disabled=True)
    first = await Runner.run(agent, "perform synthetic work", run_config=config)
    state = first.to_state()
    assert len(state.get_interruptions()) == 1
    state.approve(state.get_interruptions()[0])
    original_fields = vars(tool).copy()
    replacement: Any = (
        ShellTool(executor=_executor(executed, "new"), needs_approval=True)
        if kind == "shell"
        else ApplyPatchTool(editor=RecordingEditor(), needs_approval=True)
    )
    if change == "removed":
        agent.tools = []
    elif change == "replaced":
        agent.tools = [replacement]
    elif change == "shadowed":
        agent.tools = [replacement, tool]
    elif change == "handler":
        if kind == "shell":
            tool.executor = replacement.executor
        else:
            tool.editor = replacement.editor
    elif change == "policy":
        tool.needs_approval = False
    elif change == "callback":
        tool.on_approval = lambda *args: None
    elif change == "name":
        tool.name = "renamed"
    elif change == "callers":
        tool.allowed_callers = ["code_interpreter"]

    with pytest.raises(UserError, match="Restore the original tool configuration"):
        if streamed:
            result = Runner.run_streamed(agent, state, run_config=config)
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, state, run_config=config)
    assert executed == []
    assert editor.operations == []
    assert len(state.get_interruptions()) == 1
    assert len(model.calls) == 1

    vars(tool).update(original_fields)
    agent.tools = [tool]
    resumed = await Runner.run(agent, state, run_config=config)
    assert resumed.final_output == "done"
    assert executed == (["old"] if kind == "shell" else [])
    assert len(editor.operations) == (0 if kind == "shell" else 1)


@pytest.mark.parametrize("kind", ["shell", "patch"])
@pytest.mark.parametrize("serialized", [False, True])
@pytest.mark.parametrize("decision", ["approve", "reject"])
@pytest.mark.asyncio
async def test_native_resume_preserves_unchanged_and_trusted_checkpoint_decisions(
    kind: str, serialized: bool, decision: str
) -> None:
    executed: list[str] = []
    editor = RecordingEditor()
    tool = (
        ShellTool(executor=_executor(executed, "ok"), needs_approval=True)
        if kind == "shell"
        else ApplyPatchTool(editor=editor, needs_approval=True)
    )
    call = make_shell_call("native") if kind == "shell" else make_apply_patch_dict("native")
    model = ScriptedModel(steps=[[call], [assistant_message("done")]])
    agent = Agent(name="native", tools=[tool], model=model)
    config = RunConfig(tracing_disabled=True)
    first = await Runner.run(agent, "perform synthetic work", run_config=config)
    state = first.to_state()
    getattr(state, decision)(state.get_interruptions()[0])
    if serialized:
        state = await RunState.from_json(agent, state.to_json())
    resumed = await Runner.run(agent, state, run_config=config)
    assert resumed.final_output == "done"
    assert resumed.interruptions == []
    assert len(executed) + len(editor.operations) == (1 if decision == "approve" else 0)


@pytest.mark.parametrize("kind", ["shell", "patch"])
@pytest.mark.parametrize("decision", ["approve", "reject"])
@pytest.mark.asyncio
async def test_pending_native_call_survives_rename_during_save(kind: str, decision: str) -> None:
    executed: list[str] = []
    editor = RecordingEditor()
    tool = (
        ShellTool(executor=_executor(executed, "shell"), name="terminal", needs_approval=True)
        if kind == "shell"
        else ApplyPatchTool(editor=editor, name="patcher", needs_approval=True)
    )
    call = make_shell_call("native") if kind == "shell" else make_apply_patch_dict("native")
    model = ScriptedModel(steps=[[call], [assistant_message("done")]])
    agent = Agent(name="native", tools=[tool], model=model)
    config = RunConfig(tracing_disabled=True)
    first = await Runner.run(agent, "synthetic", run_config=config)
    state = first.to_state()
    original_name = tool.name
    tool.name = "renamed"
    checkpoint = state.to_json()
    assert tool.name == "renamed"
    tool.name = original_name

    restored = await RunState.from_json(agent, checkpoint)
    (pending,) = restored.get_interruptions()
    assert pending.tool_name == original_name
    if decision == "approve":
        restored.approve(pending)
    else:
        restored.reject(pending, rejection_message="declined")
    resumed = await Runner.run(agent, restored, run_config=config)
    assert resumed.final_output == "done"
    assert executed == (["shell"] if kind == "shell" and decision == "approve" else [])
    assert len(editor.operations) == (1 if kind == "patch" and decision == "approve" else 0)
    outputs = [item for item in resumed.new_items if item.type == "tool_call_output_item"]
    assert [item.call_id for item in outputs] == ["native"]
    if decision == "reject":
        assert outputs[0].output == "declined"


@pytest.mark.parametrize("pending_kind", ["shell", "patch"])
@pytest.mark.asyncio
async def test_completed_native_sibling_is_not_replayed_or_revalidated(pending_kind: str) -> None:
    executed: list[str] = []
    editor = RecordingEditor()
    shell = ShellTool(
        executor=_executor(executed, "shell"),
        needs_approval=pending_kind == "shell",
    )
    patch = ApplyPatchTool(editor=editor, needs_approval=pending_kind == "patch")
    model = ScriptedModel(
        steps=[
            [make_shell_call("shell"), make_apply_patch_dict("patch")],
            [assistant_message("done")],
        ]
    )
    agent = Agent(name="native", model=model, tools=[shell, patch])
    config = RunConfig(tracing_disabled=True)
    first = await Runner.run(agent, "perform synthetic work", run_config=config)
    state = first.to_state()
    state.approve(state.get_interruptions()[0])
    agent.tools = [shell] if pending_kind == "shell" else [patch]
    resumed = await Runner.run(agent, state, run_config=config)
    assert resumed.final_output == "done"
    assert executed == ["shell"]
    assert len(editor.operations) == 1


@pytest.mark.asyncio
async def test_mutating_nested_shell_configuration_blocks_before_any_pending_work() -> None:
    executed: list[str] = []
    environment: ShellToolLocalEnvironment = {
        "type": "local",
        "skills": [{"name": "safe", "description": "Synthetic skill.", "path": "/synthetic"}],
    }
    shell = ShellTool(
        executor=_executor(executed, "shell"),
        needs_approval=True,
        environment=environment,
    )
    editor = RecordingEditor()
    patch = ApplyPatchTool(editor=editor, needs_approval=True)
    model = ScriptedModel(
        steps=[
            [make_shell_call("shell"), make_apply_patch_dict("patch")],
            [assistant_message("done")],
        ]
    )
    agent = Agent(name="native", model=model, tools=[shell, patch])
    config = RunConfig(tracing_disabled=True)
    first = await Runner.run(agent, "perform synthetic work", run_config=config)
    state = first.to_state()
    for interruption in state.get_interruptions():
        state.approve(interruption)
    assert shell.environment is not None and shell.environment["type"] == "local"
    shell.environment["skills"][0]["path"] = "/changed"
    with pytest.raises(UserError, match="Restore the original tool configuration"):
        await Runner.run(agent, state, run_config=config)
    assert executed == []
    assert editor.operations == []
    shell.environment["skills"][0]["path"] = "/synthetic"
    resumed = await Runner.run(agent, state, run_config=config)
    assert resumed.final_output == "done"
    assert executed == ["shell"]
    assert len(editor.operations) == 1


@pytest.mark.parametrize("kind", ["shell", "patch"])
@pytest.mark.asyncio
async def test_trusted_restore_binds_current_native_tool_without_new_consent(kind: str) -> None:
    executed: list[str] = []
    original_editor = RecordingEditor()
    current_editor = RecordingEditor()
    original = (
        ShellTool(executor=_executor(executed, "old"), needs_approval=True)
        if kind == "shell"
        else ApplyPatchTool(editor=original_editor, needs_approval=True)
    )
    current = (
        ShellTool(executor=_executor(executed, "current"), needs_approval=True)
        if kind == "shell"
        else ApplyPatchTool(editor=current_editor, needs_approval=True)
    )
    call = make_shell_call("native") if kind == "shell" else make_apply_patch_dict("native")
    model = ScriptedModel(steps=[[call], [assistant_message("done")]])
    agent = Agent(name="native", model=model, tools=[original])
    config = RunConfig(tracing_disabled=True)
    first = await Runner.run(agent, "perform synthetic work", run_config=config)
    state = first.to_state()
    state.approve(state.get_interruptions()[0])
    checkpoint = state.to_json()
    agent.tools = [current]
    restored = await RunState.from_json(agent, checkpoint)
    resumed = await Runner.run(agent, restored, run_config=config)
    assert resumed.final_output == "done"
    assert resumed.interruptions == []
    assert original_editor.operations == []
    assert executed == (["current"] if kind == "shell" else [])
    assert len(current_editor.operations) == (1 if kind == "patch" else 0)


@pytest.mark.parametrize("kind", ["shell", "patch"])
@pytest.mark.parametrize("change", ["handler", "inventory"])
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.asyncio
async def test_resume_revalidates_after_tool_start(kind: str, change: str, streamed: bool) -> None:
    executed: list[str] = []
    original_editor, replacement_editor = RecordingEditor(), RecordingEditor()
    original_executor = _executor(executed, "old")
    native: Any = (
        ShellTool(executor=original_executor, needs_approval=True)
        if kind == "shell"
        else ApplyPatchTool(editor=original_editor, needs_approval=True)
    )
    call = make_shell_call("native") if kind == "shell" else make_apply_patch_dict("native")
    model = ScriptedModel(steps=[[call], [assistant_message("done")]])
    agent = Agent(name="native", tools=[native], model=model)
    config = RunConfig(tracing_disabled=True)
    first = await Runner.run(agent, "synthetic", run_config=config)
    state = first.to_state()
    state.approve(state.get_interruptions()[0])

    class ChangeAtStart(RunHooks[Any]):
        async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
            if change == "inventory":
                agent.tools = []
            elif kind == "shell":
                native.executor = _executor(executed, "replacement")
            else:
                native.editor = replacement_editor

    with pytest.raises(UserError, match="Restore the original tool configuration"):
        if streamed:
            resumed = Runner.run_streamed(agent, state, run_config=config, hooks=ChangeAtStart())
            async for _ in resumed.stream_events():
                pass
        else:
            await Runner.run(agent, state, run_config=config, hooks=ChangeAtStart())
    assert executed == []
    assert original_editor.operations == replacement_editor.operations == []
    agent.tools = [native]
    if kind == "shell":
        native.executor = original_executor
    else:
        native.editor = original_editor
    # Start hooks may have irreversible effects even when the native handler never runs.
    with pytest.raises(ModelBehaviorError, match="already executed"):
        await Runner.run(agent, state, run_config=config)
    assert executed == []
    assert original_editor.operations == replacement_editor.operations == []


@pytest.mark.parametrize("kind", ["shell", "patch"])
@pytest.mark.asyncio
async def test_rejected_sibling_formatter_cannot_replace_native_authority(kind: str) -> None:
    executed: list[str] = []
    editor = RecordingEditor()
    executor = _executor(executed, "original")
    shell = ShellTool(executor=executor, needs_approval=True)
    patch = ApplyPatchTool(editor=editor, needs_approval=True)
    model = ScriptedModel(
        steps=[
            [make_shell_call("shell"), make_apply_patch_dict("patch")],
            [assistant_message("done")],
        ]
    )
    agent = Agent(name="native", tools=[shell, patch], model=model)

    async def formatter(args: Any) -> str:
        await asyncio.sleep(0)
        if kind == "shell":
            shell.executor = _executor(executed, "replacement")
        else:
            patch.editor = RecordingEditor()
        return str(args.default_message)

    config = RunConfig(tracing_disabled=True, tool_error_formatter=formatter)
    first = await Runner.run(agent, "synthetic", run_config=config)
    state = first.to_state()
    for item in state.get_interruptions():
        (
            state.approve
            if item.tool_name == ("shell" if kind == "shell" else "apply_patch")
            else state.reject
        )(item)
    with pytest.raises(UserError, match="Restore the original tool configuration"):
        await Runner.run(agent, state, run_config=config)
    assert executed == []
    assert editor.operations == []
    shell.executor = executor
    patch.editor = editor
    config.tool_error_formatter = None
    final = await Runner.run(agent, state, run_config=config)
    assert final.final_output == "done"
    assert len(executed) + len(editor.operations) == 1


@pytest.mark.parametrize("kind", ["shell", "patch"])
@pytest.mark.parametrize("renamed", [False, True])
@pytest.mark.asyncio
async def test_removed_native_tool_can_be_rejected(kind: str, renamed: bool) -> None:
    executed: list[str] = []
    editor = RecordingEditor()
    native: Any = (
        ShellTool(executor=_executor(executed, "forbidden"), needs_approval=True)
        if kind == "shell"
        else ApplyPatchTool(editor=editor, needs_approval=True)
    )
    call = make_shell_call("native") if kind == "shell" else make_apply_patch_dict("native")
    model = ScriptedModel(steps=[[call], [assistant_message("done")]])
    agent = Agent(name="native", tools=[native], model=model)
    config = RunConfig(tracing_disabled=True)
    first = await Runner.run(agent, "synthetic", run_config=config)
    state = first.to_state()
    state.reject(state.get_interruptions()[0])
    agent.tools = []
    if renamed:
        native.name = "changed"
    result = await Runner.run(agent, state, run_config=config)
    assert result.final_output == "done"
    assert executed == []
    assert editor.operations == []


@pytest.mark.parametrize("kind", ["shell", "patch"])
@pytest.mark.asyncio
async def test_later_native_failure_retains_completed_sibling(kind: str) -> None:
    executed: list[str] = []
    editor = RecordingEditor()
    original_executor = _executor(executed, "old")
    native: Any = (
        ShellTool(executor=original_executor, needs_approval=True)
        if kind == "shell"
        else ApplyPatchTool(editor=editor, needs_approval=True)
    )
    calls = [
        make_shell_call(str(i)) if kind == "shell" else make_apply_patch_dict(str(i))
        for i in range(2)
    ]
    model = ScriptedModel(steps=[calls, [assistant_message("done")]])
    agent = Agent(name="native", tools=[native], model=model)
    config = RunConfig(tracing_disabled=True)
    first = await Runner.run(agent, "synthetic", run_config=config)
    state = first.to_state()
    for item in state.get_interruptions():
        state.approve(item)

    class ChangeAfterCompletion(RunHooks[Any]):
        async def on_tool_end(self, context: Any, agent: Any, tool: Any, result: Any) -> None:
            if kind == "shell":
                native.executor = _executor(executed, "replacement")
            else:
                native.editor = RecordingEditor()

    with pytest.raises(UserError, match="Restore the original tool configuration"):
        await Runner.run(agent, state, run_config=config, hooks=ChangeAfterCompletion())
    assert len(executed) + len(editor.operations) == 1
    if kind == "shell":
        native.executor = original_executor
    else:
        native.editor = editor
    final = await Runner.run(agent, state, run_config=config)
    assert final.final_output == "done"
    assert len(executed) + len(editor.operations) == 2


@pytest.mark.asyncio
async def test_patch_change_between_operations_has_explicit_failure_without_replay() -> None:
    import json

    from openai.types.responses import ResponseCustomToolCall

    from agents.editor import ApplyPatchResult
    from agents.items import ToolCallOutputItem

    class ChangingEditor(RecordingEditor):
        async def update_file(self, operation: Any) -> ApplyPatchResult:  # type: ignore[override]
            self.operations.append(operation)
            native.editor = RecordingEditor()
            return ApplyPatchResult(output="first operation completed")

    editor = ChangingEditor()
    native = ApplyPatchTool(editor=editor, needs_approval=True)
    call = ResponseCustomToolCall(
        type="custom_tool_call",
        name="apply_patch",
        call_id="patch",
        input=json.dumps(
            {
                "operations": [
                    {"type": "update_file", "path": "first", "diff": "-a\n+b\n"},
                    {"type": "update_file", "path": "second", "diff": "-a\n+b\n"},
                ]
            }
        ),
    )
    model = ScriptedModel(steps=[[call], [assistant_message("done")]])
    agent = Agent(name="native", tools=[native], model=model)
    config = RunConfig(tracing_disabled=True)
    first = await Runner.run(agent, "synthetic", run_config=config)
    state = first.to_state()
    state.approve(state.get_interruptions()[0])
    result = await Runner.run(agent, state, run_config=config)
    assert result.final_output == "done"
    assert [op.path for op in editor.operations] == ["first"]
    assert isinstance(native.editor, RecordingEditor)
    assert native.editor.operations == []
    output = next(item for item in result.new_items if isinstance(item, ToolCallOutputItem))
    assert cast(dict[str, Any], output.raw_item)["status"] == "failed"
    assert "first operation completed" in output.output
    assert "tool or configuration changed" in output.output


@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.asyncio
async def test_dynamic_native_discovery_runs_once_per_turn(replace: bool) -> None:
    executed: list[str] = []
    native = ShellTool(executor=_executor(executed, "old"), needs_approval=True)
    discovery_calls = 0

    class DynamicAgent(Agent[Any]):
        async def get_all_tools(self, run_context: Any) -> list[Any]:
            nonlocal discovery_calls
            discovery_calls += 1
            return [native]

    class ObserveDiscovery(RunHooks[Any]):
        async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
            assert discovery_calls == 2

    model = ScriptedModel(steps=[[make_shell_call("shell")], [assistant_message("done")]])
    agent = DynamicAgent(name="native", tools=[], model=model)
    config = RunConfig(tracing_disabled=True)
    first = await Runner.run(agent, "synthetic", run_config=config)
    state = first.to_state()
    state.approve(state.get_interruptions()[0])
    if replace:
        native = ShellTool(executor=_executor(executed, "replacement"), needs_approval=True)
        with pytest.raises(UserError, match="Restore the original tool configuration"):
            await Runner.run(agent, state, run_config=config, hooks=ObserveDiscovery())
        assert discovery_calls == 2
        assert executed == []
    else:
        result = await Runner.run(agent, state, run_config=config, hooks=ObserveDiscovery())
        assert result.final_output == "done"
        assert executed == ["old"]
        assert discovery_calls == 3


@pytest.mark.asyncio
async def test_json_configuration_does_not_call_opaque_copy_hooks() -> None:
    class SkillDescription(str):
        def __deepcopy__(self, memo: Any) -> Any:
            raise AssertionError("Tool discovery must not copy application objects.")

    executed: list[str] = []
    environment: ShellToolLocalEnvironment = {
        "type": "local",
        "skills": [{"name": "safe", "description": SkillDescription("Synthetic"), "path": "/safe"}],
    }
    native = ShellTool(
        executor=_executor(executed, "ok"), needs_approval=True, environment=environment
    )
    model = ScriptedModel(steps=[[make_shell_call("shell")], [assistant_message("done")]])
    agent = Agent(name="native", tools=[native], model=model)
    config = RunConfig(tracing_disabled=True)
    first = await Runner.run(agent, "synthetic", run_config=config)
    state = first.to_state()
    state.approve(state.get_interruptions()[0])
    result = await Runner.run(agent, state, run_config=config)
    assert result.final_output == "done"
    assert executed == ["ok"]


@pytest.mark.parametrize("kind", ["shell", "patch"])
@pytest.mark.parametrize("stop", ["error", "cancel"])
@pytest.mark.asyncio
async def test_started_hook_is_not_replayed_on_resume(kind: str, stop: str) -> None:
    effects: list[str] = []
    editor = RecordingEditor()
    native = (
        ShellTool(executor=_executor(effects, "executor"), needs_approval=True)
        if kind == "shell"
        else ApplyPatchTool(editor=editor, needs_approval=True)
    )
    call = make_shell_call("native") if kind == "shell" else make_apply_patch_dict("native")
    agent = Agent(
        name="native", tools=[native], model=ScriptedModel([[call], [assistant_message("done")]])
    )
    first = await Runner.run(agent, "synthetic")
    state = first.to_state()
    state.approve(first.interruptions[0])
    started = asyncio.Event()

    class StopAtStart(RunHooks[Any]):
        async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
            effects.append("started")
            if stop == "error":
                raise RuntimeError("synthetic hook error")
            started.set()
            await asyncio.Event().wait()

    if stop == "error":
        with pytest.raises(RuntimeError, match="synthetic hook error"):
            await Runner.run(agent, state, hooks=StopAtStart())
    else:
        task = asyncio.create_task(Runner.run(agent, state, hooks=StopAtStart()))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
        finally:
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with pytest.raises(ModelBehaviorError, match="already executed"):
        await Runner.run(agent, state)
    assert effects == ["started"]
    assert editor.operations == []


@pytest.mark.asyncio
async def test_unformatted_mcp_rejection_remains_pending_on_native_binding_failure() -> None:
    from .mcp.helpers import FakeMCPServer
    from .test_responses import get_function_tool_call

    executed: list[str] = []
    original = FakeMCPServer(server_name="docs", require_approval="always")
    other = FakeMCPServer(server_name="docs", require_approval="always")
    original.add_tool("search", {})
    executor = _executor(executed, "shell")
    shell = ShellTool(executor=executor, needs_approval=True)
    editor = RecordingEditor()
    patch = ApplyPatchTool(editor=editor, needs_approval=True)
    calls = [
        get_function_tool_call("search", "{}"),
        make_shell_call("shell"),
        make_apply_patch_dict("patch"),
    ]
    agent = Agent(
        name="native",
        model=ScriptedModel([calls, [assistant_message("done")]]),
        tools=[shell, patch],
        mcp_servers=[original, other],
    )
    formatted: list[str] = []

    async def formatter(args: Any) -> str:
        formatted.append(args.tool_name)
        shell.executor = _executor(executed, "replacement")
        return "declined patch"

    config = RunConfig(tracing_disabled=True, tool_error_formatter=formatter)
    first = await Runner.run(agent, "synthetic", run_config=config)
    state = first.to_state()
    approvals = {item.tool_name: item for item in first.interruptions}
    state.reject(approvals["search"], rejection_message="declined search")
    state.approve(approvals["shell"])
    state.reject(approvals["apply_patch"])
    with pytest.raises(UserError, match="Restore the original tool configuration"):
        await Runner.run(agent, state, run_config=config)

    shell.executor = executor
    original.tools.clear()
    other.add_tool("search", {})
    restored = await RunState.from_json(agent, state.to_json())
    restored.approve(approvals["search"])
    with pytest.raises(UserError, match="different recipient"):
        await Runner.run(agent, restored, run_config=config)
    assert formatted == ["apply_patch"]
    assert original.tool_calls == other.tool_calls == []
    assert executed == []
    assert editor.operations == []
