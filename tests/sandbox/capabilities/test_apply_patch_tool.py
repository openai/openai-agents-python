from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable
from pathlib import Path, PureWindowsPath
from typing import Any, cast

import pytest

import agents.sandbox.apply_patch as sandbox_apply_patch
from agents import Agent, ApplyPatchTool, CustomTool, RunHooks
from agents.editor import ApplyPatchOperation, ApplyPatchResult
from agents.items import ToolApprovalItem, ToolCallOutputItem
from agents.models.openai_responses import Converter
from agents.run import RunConfig
from agents.run_context import RunContextWrapper
from agents.run_internal.run_steps import NextStepInterruption, ToolRunApplyPatchCall, ToolRunCustom
from agents.run_internal.tool_actions import ApplyPatchAction, CustomToolAction
from agents.run_state import RunState
from agents.sandbox import SandboxWorkspaceScope
from agents.sandbox.capabilities.tools import SandboxApplyPatchEditor, SandboxApplyPatchTool
from agents.sandbox.errors import ApplyPatchDecodeError, ApplyPatchFileNotFoundError
from agents.sandbox.types import User
from agents.testing import scripted_sandbox_session
from tests.sandbox._apply_patch_test_session import (
    ApplyPatchSession,
    ProviderNotFoundApplyPatchSession,
    UserRecordingApplyPatchSession,
)
from tests.utils.hitl import make_context_wrapper


class TestSandboxApplyPatchTool:
    def test_exposes_custom_apply_patch_tool(self) -> None:
        tool = SandboxApplyPatchTool(session=scripted_sandbox_session())

        assert isinstance(tool, CustomTool)
        assert tool.name == "apply_patch"
        assert tool.tool_config["type"] == "custom"
        assert tool.tool_config["name"] == "apply_patch"
        assert tool.tool_config["format"]["type"] == "grammar"
        assert tool.tool_config["format"]["syntax"] == "lark"

    def test_grammar_requires_update_diff_after_optional_move(self) -> None:
        tool = SandboxApplyPatchTool(session=scripted_sandbox_session())

        grammar = cast(dict[str, Any], tool.tool_config["format"])["definition"]
        assert isinstance(grammar, str)
        update_rule = next(line for line in grammar.splitlines() if line.startswith("update_hunk:"))
        assert update_rule == 'update_hunk: "*** Update File: " filename LF change_move? change'

        description = tool.tool_config["description"]
        assert isinstance(description, str)
        assert (
            'UpdateFile := "*** Update File: " path NEWLINE [ MoveTo ] Hunk { Hunk }' in description
        )

    def test_converter_uses_sandbox_custom_apply_patch_tool_config(self) -> None:
        tool = SandboxApplyPatchTool(session=scripted_sandbox_session())

        converted = Converter.convert_tools([tool], handoffs=[])

        assert converted.tools[0]["type"] == "custom"
        assert converted.tools[0]["name"] == "apply_patch"
        description = converted.tools[0]["description"]
        assert isinstance(description, str)
        assert "This is a FREEFORM tool" in description
        assert "A full patch can combine several operations" in description
        tool_format = cast(dict[str, Any], converted.tools[0]["format"])
        assert tool_format["syntax"] == "lark"
        assert tool_format["definition"] == tool.tool_config["format"]["definition"]

    @pytest.mark.parametrize(
        "update_body",
        [
            "",
            "*** Move to: moved.txt\n",
        ],
        ids=["empty", "move-only"],
    )
    @pytest.mark.asyncio
    async def test_runtime_rejects_updates_without_diff(self, update_body: str) -> None:
        tool = SandboxApplyPatchTool(session=scripted_sandbox_session())

        result = await _execute_custom_tool_call(
            tool,
            context_wrapper=make_context_wrapper(),
            raw_input=(
                f"*** Begin Patch\n*** Update File: notes.txt\n{update_body}*** End Patch\n"
            ),
        )

        assert isinstance(result, ToolCallOutputItem)
        assert "Update File patch for notes.txt must include a hunk" in result.output

    def test_needs_approval_exposes_operation_typed_setting(self) -> None:
        async def needs_approval(
            _ctx: RunContextWrapper[Any], operation: ApplyPatchOperation, _call_id: str
        ) -> bool:
            return operation.type != "create_file"

        tool = SandboxApplyPatchTool(
            session=scripted_sandbox_session(), needs_approval=needs_approval
        )

        assert cast(object, tool.needs_approval) is needs_approval
        assert cast(object, tool.operation_needs_approval) is needs_approval

    @pytest.mark.asyncio
    async def test_public_needs_approval_assignment_drives_runtime_approval(self) -> None:
        async def needs_approval(
            _ctx: RunContextWrapper[Any], operation: ApplyPatchOperation, _call_id: str
        ) -> bool:
            return operation.type == "delete_file"

        tool = SandboxApplyPatchTool(session=scripted_sandbox_session())
        tool.needs_approval = needs_approval

        result = await _execute_custom_tool_call(
            tool,
            context_wrapper=make_context_wrapper(),
            raw_input="*** Begin Patch\n*** Delete File: notes.txt\n*** End Patch\n",
        )

        assert isinstance(result, ToolApprovalItem)

    @pytest.mark.parametrize(
        ("operation_payload", "expected_path", "expected_move_to"),
        [
            (
                {
                    "type": "create_file",
                    "path": r"sensitive\secret.txt",
                    "diff": "+secret\n",
                },
                "sensitive/secret.txt",
                None,
            ),
            (
                {
                    "type": "update_file",
                    "path": "notes.txt",
                    "move_to": r"sensitive\secret.txt",
                    "diff": "@@\n-old\n+new\n",
                },
                "notes.txt",
                "sensitive/secret.txt",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_needs_approval_receives_canonical_paths(
        self,
        operation_payload: dict[str, object],
        expected_path: str,
        expected_move_to: str | None,
    ) -> None:
        checked_paths: list[tuple[str, str | None]] = []

        async def needs_approval(
            _ctx: RunContextWrapper[Any], operation: ApplyPatchOperation, _call_id: str
        ) -> bool:
            checked_paths.append((operation.path, operation.move_to))
            return operation.path == "sensitive/secret.txt" or operation.move_to == (
                "sensitive/secret.txt"
            )

        tool = SandboxApplyPatchTool(
            session=ApplyPatchSession(),
            needs_approval=needs_approval,
        )

        result = await _execute_custom_tool_call(
            tool,
            context_wrapper=make_context_wrapper(),
            raw_input=json.dumps(operation_payload),
        )

        assert isinstance(result, ToolApprovalItem)
        assert checked_paths == [(expected_path, expected_move_to)]

    @pytest.mark.asyncio
    async def test_custom_patch_uses_enclosing_call_id_for_every_operation(self) -> None:
        checked: list[tuple[str, str | None, str]] = []
        executed: list[tuple[str, str | None]] = []

        async def needs_approval(
            _ctx: RunContextWrapper[Any], operation: ApplyPatchOperation, call_id: str
        ) -> bool:
            checked.append((operation.path, operation.call_id, call_id))
            return False

        class RecordingEditor(SandboxApplyPatchEditor):
            async def create_file(self, operation: ApplyPatchOperation) -> ApplyPatchResult:
                executed.append((operation.path, operation.call_id))
                return await super().create_file(operation)

        # Keep the files in memory so the test can verify both edits under the scoped cwd.
        session = ApplyPatchSession()
        scope = SandboxWorkspaceScope.from_cwd("tasks")
        tool = SandboxApplyPatchTool(
            session=session, workspace_scope=scope, needs_approval=needs_approval
        )
        tool.editor = RecordingEditor(session, workspace_scope=scope)

        result = await _execute_custom_tool_call(
            tool,
            context_wrapper=make_context_wrapper(),
            call_id="outer",
            raw_input=json.dumps(
                [
                    {"type": "create_file", "path": "a", "diff": "+a\n", "call_id": "inner"},
                    {"type": "create_file", "path": "b", "diff": "+b\n"},
                ]
            ),
        )

        assert checked == [("tasks/a", "outer", "outer"), ("tasks/b", "outer", "outer")]
        assert executed == [("a", "outer"), ("b", "outer")]
        assert result.output == "Created a\nCreated b"
        assert session.files == {Path("/workspace/tasks/a"): b"a", Path("/workspace/tasks/b"): b"b"}

    @pytest.mark.parametrize("round_trip", [False, True], ids=["in-memory", "json"])
    @pytest.mark.parametrize("native_approved", [True, False])
    @pytest.mark.parametrize("sandbox_approved", [True, False])
    @pytest.mark.parametrize("sandbox_always", [False, True], ids=["once", "always"])
    @pytest.mark.asyncio
    async def test_multi_operation_checker_ignores_native_sticky_approval(
        self,
        native_approved: bool,
        sandbox_approved: bool,
        sandbox_always: bool,
        round_trip: bool,
    ) -> None:
        checked_paths: list[str] = []

        async def needs_approval(
            _ctx: RunContextWrapper[Any], operation: ApplyPatchOperation, _call_id: str
        ) -> bool:
            checked_paths.append(operation.path)
            return operation.type == "delete_file"

        protected_path = Path("/workspace/protected.txt")
        session = ApplyPatchSession()
        session.files[protected_path] = b"protected"
        tool = SandboxApplyPatchTool(session=session, needs_approval=needs_approval)
        context = make_context_wrapper()
        native_approval = ToolApprovalItem(
            agent=Agent(name="patcher"),
            raw_item={
                "type": "apply_patch_call",
                "call_id": "native_apply",
                "operation": {"type": "create_file", "path": "native.txt", "diff": "+native\n"},
            },
            tool_name="apply_patch",
        )
        if native_approved:
            context.approve_tool(native_approval, always_approve=True)
        else:
            context.reject_tool(
                native_approval, always_reject=True, rejection_message="Native patch denied"
            )
        raw_input = (
            "*** Begin Patch\n*** Add File: harmless.txt\n+harmless\n"
            "*** Delete File: protected.txt\n*** End Patch\n"
        )

        result = await _execute_custom_tool_call(tool, context_wrapper=context, raw_input=raw_input)

        assert isinstance(result, ToolApprovalItem)
        assert checked_paths == ["harmless.txt", "protected.txt"]
        assert session.files == {protected_path: b"protected"}
        state = RunState(context=context, original_input="patch", starting_agent=result.agent)
        state._current_step = NextStepInterruption(interruptions=[result])
        if round_trip:
            state = await RunState.from_json(result.agent, state.to_json())
        if sandbox_approved:
            state.approve(state.get_interruptions()[0], always_approve=sandbox_always)
        else:
            state.reject(
                state.get_interruptions()[0],
                always_reject=sandbox_always,
                rejection_message="Sandbox patch denied",
            )
        if round_trip:
            state = await RunState.from_json(result.agent, state.to_json())
        assert state._context is not None

        resumed = await _execute_custom_tool_call(
            tool, context_wrapper=state._context, raw_input=raw_input
        )

        assert isinstance(resumed, ToolCallOutputItem)
        if sandbox_approved:
            assert session.files == {Path("/workspace/harmless.txt"): b"harmless"}
        else:
            assert resumed.output == "Sandbox patch denied"
            assert session.files == {protected_path: b"protected"}

        native_tool = ApplyPatchTool(editor=tool.editor, needs_approval=native_approved)
        native_result = await ApplyPatchAction.execute(
            agent=Agent(name="patcher", tools=[native_tool]),
            call=ToolRunApplyPatchCall(
                tool_call={
                    "type": "apply_patch_call",
                    "call_id": "native_followup",
                    "operation": {
                        "type": "create_file",
                        "path": "native.txt",
                        "diff": "+native\n",
                    },
                },
                apply_patch_tool=native_tool,
            ),
            hooks=RunHooks[Any](),
            context_wrapper=state._context,
            config=RunConfig(),
        )

        assert isinstance(native_result, ToolCallOutputItem)
        if native_approved:
            assert session.files[Path("/workspace/native.txt")] == b"native"
        else:
            assert native_result.output == "Native patch denied"
            assert Path("/workspace/native.txt") not in session.files

        if sandbox_always:
            tool.needs_approval = sandbox_approved
            sandbox_result = await _execute_custom_tool_call(
                tool,
                context_wrapper=state._context,
                call_id="sandbox_followup",
                raw_input="*** Begin Patch\n*** Add File: sandbox.txt\n+sandbox\n*** End Patch\n",
            )

            assert isinstance(sandbox_result, ToolCallOutputItem)
            if sandbox_approved:
                assert session.files[Path("/workspace/sandbox.txt")] == b"sandbox"
            else:
                assert sandbox_result.output == "Sandbox patch denied"
                assert Path("/workspace/sandbox.txt") not in session.files

    @pytest.mark.parametrize("approved", [True, False], ids=["approved", "rejected"])
    @pytest.mark.asyncio
    async def test_multi_operation_checker_stops_when_approval_resolves(
        self,
        approved: bool,
    ) -> None:
        checker_started = asyncio.Event()
        release_checker = asyncio.Event()
        checked_paths: list[str] = []

        async def needs_approval(
            _ctx: RunContextWrapper[Any], operation: ApplyPatchOperation, _call_id: str
        ) -> bool:
            checked_paths.append(operation.path)
            if len(checked_paths) > 1:
                raise AssertionError("resolved approval must stop later callbacks")
            checker_started.set()
            await release_checker.wait()
            return False

        session = ApplyPatchSession()
        tool = SandboxApplyPatchTool(session=session, needs_approval=needs_approval)
        context_wrapper = make_context_wrapper()
        raw_input = (
            "*** Begin Patch\n"
            "*** Add File: first.txt\n"
            "+first\n"
            "*** Add File: second.txt\n"
            "+second\n"
            "*** End Patch\n"
        )
        approval_item = ToolApprovalItem(
            agent=Agent(name="patcher"),
            raw_item={
                "type": "custom_tool_call",
                "name": tool.name,
                "call_id": "call_apply",
                "input": raw_input,
            },
            tool_name=tool.name,
        )
        execution_task = asyncio.create_task(
            _execute_custom_tool_call(
                tool,
                context_wrapper=context_wrapper,
                raw_input=raw_input,
            )
        )
        try:
            await asyncio.wait_for(checker_started.wait(), timeout=1)
            if approved:
                context_wrapper.approve_tool(approval_item)
            else:
                context_wrapper.reject_tool(approval_item)
            release_checker.set()
            result = await execution_task
        finally:
            release_checker.set()

        assert checked_paths == ["first.txt"]
        assert isinstance(result, ToolCallOutputItem)
        if approved:
            assert session.files[Path("/workspace/first.txt")] == b"first"
            assert session.files[Path("/workspace/second.txt")] == b"second"
        else:
            assert session.files == {}

    @pytest.mark.asyncio
    async def test_invalid_patch_input_surfaces_tool_error_after_approval_precheck(self) -> None:
        tool = SandboxApplyPatchTool(session=scripted_sandbox_session(), needs_approval=True)

        result = await _execute_custom_tool_call(
            tool,
            context_wrapper=make_context_wrapper(),
            raw_input="not a valid patch",
        )

        assert isinstance(result, ToolCallOutputItem)
        assert "apply_patch input must start with '*** Begin Patch'" in result.output

    @pytest.mark.asyncio
    async def test_editor_create_update_delete_round_trip(self) -> None:
        session = ApplyPatchSession()
        tool = SandboxApplyPatchTool(session=session)

        create_result = await cast(
            Awaitable[ApplyPatchResult],
            tool.editor.create_file(
                ApplyPatchOperation(
                    type="create_file",
                    path="notes.txt",
                    diff="+hello\n+world\n",
                )
            ),
        )
        assert isinstance(create_result, ApplyPatchResult)
        assert create_result.output == "Created notes.txt"
        assert session.files[Path("/workspace/notes.txt")] == b"hello\nworld"

        update_result = await cast(
            Awaitable[ApplyPatchResult],
            tool.editor.update_file(
                ApplyPatchOperation(
                    type="update_file",
                    path="notes.txt",
                    diff="@@\n-hello\n+hi\n world\n",
                )
            ),
        )
        assert isinstance(update_result, ApplyPatchResult)
        assert update_result.output == "Updated notes.txt"
        assert session.files[Path("/workspace/notes.txt")] == b"hi\nworld"

        delete_result = await cast(
            Awaitable[ApplyPatchResult],
            tool.editor.delete_file(
                ApplyPatchOperation(
                    type="delete_file",
                    path="notes.txt",
                )
            ),
        )
        assert isinstance(delete_result, ApplyPatchResult)
        assert delete_result.output == "Deleted notes.txt"
        assert Path("/workspace/notes.txt") not in session.files

    @pytest.mark.asyncio
    async def test_editor_scopes_paths_and_move_outputs_to_run_cwd(self) -> None:
        session = ApplyPatchSession()
        tool = SandboxApplyPatchTool(
            session=session,
            workspace_scope=SandboxWorkspaceScope.from_cwd("tasks/a"),
        )

        create_result = await tool.editor.create_file(
            ApplyPatchOperation(
                type="create_file",
                path="notes.txt",
                diff="+hello\n",
            )
        )
        move_result = await tool.editor.update_file(
            ApplyPatchOperation(
                type="update_file",
                path="notes.txt",
                diff="@@\n-hello\n+hi\n",
                move_to="archive/notes.txt",
            )
        )

        assert create_result.output == "Created notes.txt"
        assert move_result.output == "Updated notes.txt\nMoved notes.txt to archive/notes.txt"
        assert Path("/workspace/tasks/a/notes.txt") not in session.files
        assert session.files[Path("/workspace/tasks/a/archive/notes.txt")] == b"hi"

    @pytest.mark.asyncio
    async def test_editor_keeps_absolute_path_behavior_with_workspace_scope(self) -> None:
        session = ApplyPatchSession()
        tool = SandboxApplyPatchTool(
            session=session,
            workspace_scope=SandboxWorkspaceScope.from_cwd("tasks/a"),
        )

        result = await tool.editor.create_file(
            ApplyPatchOperation(
                type="create_file",
                path="/workspace/root.txt",
                diff="+root\n",
            )
        )

        assert result.output == "Created root.txt"
        assert session.files[Path("/workspace/root.txt")] == b"root"

    @pytest.mark.asyncio
    async def test_editor_scoped_missing_error_uses_model_relative_path(self) -> None:
        session = ProviderNotFoundApplyPatchSession()
        tool = SandboxApplyPatchTool(
            session=session,
            workspace_scope=SandboxWorkspaceScope.from_cwd("tasks/a"),
        )

        with pytest.raises(ApplyPatchFileNotFoundError) as exc_info:
            await tool.editor.update_file(
                ApplyPatchOperation(
                    type="update_file",
                    path="missing.txt",
                    diff="@@\n-old\n+new\n",
                )
            )

        assert str(exc_info.value) == "apply_patch missing file: missing.txt"
        assert exc_info.value.context["path"] == "missing.txt"
        assert "/provider/private/root" not in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_editor_scoped_decode_error_uses_posix_model_relative_path_on_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sandbox_apply_patch, "Path", PureWindowsPath)
        session = ApplyPatchSession()
        session.files[Path("/workspace/tasks/a/nested/binary.txt")] = b"\xff\xfe\xfd"
        tool = SandboxApplyPatchTool(
            session=session,
            workspace_scope=SandboxWorkspaceScope.from_cwd("tasks/a"),
        )

        with pytest.raises(ApplyPatchDecodeError) as exc_info:
            await tool.editor.update_file(
                ApplyPatchOperation(
                    type="update_file",
                    path="nested/binary.txt",
                    diff="@@\n+replacement\n",
                )
            )

        assert str(exc_info.value) == "apply_patch could not decode file: nested/binary.txt"
        assert exc_info.value.context["path"] == "nested/binary.txt"
        assert "/workspace/tasks/a" not in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_editor_scoped_decode_error_keeps_posix_absolute_path_on_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sandbox_apply_patch, "Path", PureWindowsPath)
        session = ApplyPatchSession()
        session.files[Path("/workspace/root/nested/binary.txt")] = b"\xff\xfe\xfd"
        tool = SandboxApplyPatchTool(
            session=session,
            workspace_scope=SandboxWorkspaceScope.from_cwd("tasks/a"),
        )

        with pytest.raises(ApplyPatchDecodeError) as exc_info:
            await tool.editor.update_file(
                ApplyPatchOperation(
                    type="update_file",
                    path="/workspace/root/nested/binary.txt",
                    diff="@@\n+replacement\n",
                )
            )

        expected_path = "/workspace/root/nested/binary.txt"
        assert str(exc_info.value) == f"apply_patch could not decode file: {expected_path}"
        assert exc_info.value.context["path"] == expected_path

    @pytest.mark.asyncio
    async def test_scoped_tool_approval_receives_execution_canonical_paths(self) -> None:
        checked_operations: list[tuple[str, str | None]] = []

        async def needs_approval(
            _ctx: RunContextWrapper[Any], operation: ApplyPatchOperation, _call_id: str
        ) -> bool:
            checked_operations.append((operation.path, operation.move_to))
            return False

        session = ApplyPatchSession()
        session.files[Path("/workspace/tasks/a/notes.txt")] = b"old\n"
        tool = SandboxApplyPatchTool(
            session=session,
            workspace_scope=SandboxWorkspaceScope.from_cwd("tasks/a"),
            needs_approval=needs_approval,
        )

        result = await _execute_custom_tool_call(
            tool,
            context_wrapper=make_context_wrapper(),
            raw_input=(
                "*** Begin Patch\n"
                "*** Update File: notes.txt\n"
                "*** Move to: moved.txt\n"
                "@@\n"
                "-old\n"
                "+new\n"
                "*** End Patch\n"
            ),
        )

        assert checked_operations == [("tasks/a/notes.txt", "tasks/a/moved.txt")]
        assert result.output == "Updated notes.txt\nMoved notes.txt to moved.txt"
        assert session.files[Path("/workspace/tasks/a/moved.txt")] == b"new\n"

    @pytest.mark.asyncio
    async def test_scoped_custom_tool_keeps_absolute_path_at_workspace_root(self) -> None:
        session = ApplyPatchSession()
        tool = SandboxApplyPatchTool(
            session=session,
            workspace_scope=SandboxWorkspaceScope.from_cwd("tasks/a"),
        )

        result = await _execute_custom_tool_call(
            tool,
            context_wrapper=make_context_wrapper(),
            raw_input=(
                "*** Begin Patch\n*** Add File: /workspace/root.txt\n+root\n*** End Patch\n"
            ),
        )

        assert result.output == "Created root.txt"
        assert session.files[Path("/workspace/root.txt")] == b"root"
        assert Path("/workspace/tasks/a/root.txt") not in session.files

    @pytest.mark.asyncio
    async def test_direct_session_apply_patch_remains_workspace_root_relative(self) -> None:
        session = ApplyPatchSession()
        tool = SandboxApplyPatchTool(
            session=session,
            workspace_scope=SandboxWorkspaceScope.from_cwd("tasks/a"),
        )

        await session.apply_patch(
            ApplyPatchOperation(
                type="create_file",
                path="direct.txt",
                diff="+root\n",
            )
        )
        await tool.editor.create_file(
            ApplyPatchOperation(
                type="create_file",
                path="tool.txt",
                diff="+scoped\n",
            )
        )

        assert session.files[Path("/workspace/direct.txt")] == b"root"
        assert session.files[Path("/workspace/tasks/a/tool.txt")] == b"scoped"

    @pytest.mark.asyncio
    async def test_editor_runs_file_operations_as_bound_user(self) -> None:
        session = UserRecordingApplyPatchSession()
        session.files[Path("/workspace/existing.txt")] = b"old\n"
        tool = SandboxApplyPatchTool(session=session, user=User(name="sandbox-user"))

        await cast(
            Awaitable[ApplyPatchResult],
            tool.editor.update_file(
                ApplyPatchOperation(
                    type="update_file",
                    path="existing.txt",
                    diff="@@\n-old\n+new\n",
                )
            ),
        )
        await cast(
            Awaitable[ApplyPatchResult],
            tool.editor.create_file(
                ApplyPatchOperation(
                    type="create_file",
                    path="created.txt",
                    diff="+created\n",
                )
            ),
        )
        await cast(
            Awaitable[ApplyPatchResult],
            tool.editor.delete_file(
                ApplyPatchOperation(
                    type="delete_file",
                    path="existing.txt",
                )
            ),
        )

        assert session.read_users == ["sandbox-user", "sandbox-user"]
        assert session.mkdir_users == ["sandbox-user", "sandbox-user"]
        assert session.write_users == ["sandbox-user", "sandbox-user"]
        assert session.rm_users == ["sandbox-user"]

    @pytest.mark.asyncio
    async def test_editor_removes_moved_source_as_bound_user(self) -> None:
        session = UserRecordingApplyPatchSession()
        session.files[Path("/workspace/existing.txt")] = b"old\n"
        tool = SandboxApplyPatchTool(session=session, user=User(name="sandbox-user"))

        result = await cast(
            Awaitable[ApplyPatchResult],
            tool.editor.update_file(
                ApplyPatchOperation(
                    type="update_file",
                    path="existing.txt",
                    diff="@@\n-old\n+new\n",
                    move_to="moved.txt",
                )
            ),
        )

        assert isinstance(result, ApplyPatchResult)
        assert result.output == "Updated existing.txt\nMoved existing.txt to moved.txt"
        assert session.read_users == ["sandbox-user"]
        assert session.mkdir_users == ["sandbox-user"]
        assert session.write_users == ["sandbox-user"]
        # Removing the source path is part of the move, so it must run as the bound user too.
        assert session.rm_users == ["sandbox-user"]
        assert session.files[Path("/workspace/moved.txt")] == b"new\n"
        assert Path("/workspace/existing.txt") not in session.files

    @pytest.mark.asyncio
    async def test_editor_move_to_same_path_does_not_remove_the_file(self) -> None:
        session = UserRecordingApplyPatchSession()
        session.files[Path("/workspace/existing.txt")] = b"old\n"
        tool = SandboxApplyPatchTool(session=session, user=User(name="sandbox-user"))

        await cast(
            Awaitable[ApplyPatchResult],
            tool.editor.update_file(
                ApplyPatchOperation(
                    type="update_file",
                    path="existing.txt",
                    diff="@@\n-old\n+new\n",
                    move_to="existing.txt",
                )
            ),
        )

        assert session.rm_users == []
        assert session.files[Path("/workspace/existing.txt")] == b"new\n"

    @pytest.mark.parametrize(
        "separator", ["\f", "\u2028", "\r"], ids=["form-feed", "unicode", "cr"]
    )
    @pytest.mark.asyncio
    async def test_custom_tool_create_preserves_embedded_separators(self, separator: str) -> None:
        session = ApplyPatchSession()
        tool = SandboxApplyPatchTool(session=session)
        path = Path("/workspace/text.txt")

        # A '+' after the embedded character is file content, not another patch line.
        context = f"section{separator}+continued"
        created = await _execute_custom_tool_call(
            tool,
            context_wrapper=make_context_wrapper(),
            raw_input=(f"*** Begin Patch\n*** Add File: text.txt\n+{context}\n*** End Patch\n"),
        )
        assert created.output == "Created text.txt"
        assert session.files[path] == context.encode()

    @pytest.mark.parametrize(
        "separator", ["\f", "\u2028", "\r"], ids=["form-feed", "unicode", "cr"]
    )
    @pytest.mark.asyncio
    async def test_custom_tool_update_preserves_embedded_separators(self, separator: str) -> None:
        session = ApplyPatchSession()
        tool = SandboxApplyPatchTool(session=session)
        path = Path("/workspace/text.txt")
        context = f"section{separator}+continued"
        original = f"old{separator}value"
        replacement = f"new{separator}value"
        session.files[path] = f"{context}\n{original}".encode()

        updated = await _execute_custom_tool_call(
            tool,
            context_wrapper=make_context_wrapper(),
            raw_input=(
                "*** Begin Patch\n*** Update File: text.txt\n@@\n"
                f" {context}\n-{original}\n+{replacement}\n*** End Patch\n"
            ),
        )
        assert updated.output == "Updated text.txt"
        assert session.files[path] == f"{context}\n{replacement}".encode()

    @pytest.mark.asyncio
    async def test_custom_tool_preserves_literal_cr_before_crlf(self) -> None:
        session = ApplyPatchSession()
        tool = SandboxApplyPatchTool(session=session)
        session.files[Path("/workspace/existing.txt")] = b"old\r\nold\r\r\nfooter\r\n"

        result = await _execute_custom_tool_call(
            tool,
            context_wrapper=make_context_wrapper(),
            raw_input=(
                "*** Begin Patch\r\n"
                "*** Update File: existing.txt\r\n@@\r\n-old\r\r\n+new\r\r\n"
                "*** Add File: created.txt\r\n+value\r\r\n+\r\n"
                "*** End Patch\r\n"
            ),
        )

        assert result.output == "Updated existing.txt\nCreated created.txt"
        assert session.files[Path("/workspace/existing.txt")] == b"old\r\nnew\r\r\nfooter\r\n"
        assert session.files[Path("/workspace/created.txt")] == b"value\r\r\n"

    @pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
    @pytest.mark.parametrize("final_newline", [False, True])
    @pytest.mark.asyncio
    async def test_custom_tool_patch_line_endings(self, newline: str, final_newline: bool) -> None:
        session = ApplyPatchSession()
        tool = SandboxApplyPatchTool(session=session)
        patch = newline.join(
            ["*** Begin Patch", "*** Add File: text.txt", "+first", "+second", "*** End Patch"]
        )
        if final_newline:
            patch += newline

        result = await _execute_custom_tool_call(
            tool, context_wrapper=make_context_wrapper(), raw_input=patch
        )

        assert result.output == "Created text.txt"
        assert session.files[Path("/workspace/text.txt")] == b"first\nsecond"

    @pytest.mark.asyncio
    async def test_custom_tool_input_create_update_move_delete(self) -> None:
        session = ApplyPatchSession()
        tool = SandboxApplyPatchTool(session=session)
        context_wrapper = make_context_wrapper()

        await _execute_custom_tool_call(
            tool,
            context_wrapper=context_wrapper,
            call_id="call_create",
            raw_input=("*** Begin Patch\n*** Add File: notes.txt\n+hello\n+world\n*** End Patch\n"),
        )
        assert session.files[Path("/workspace/notes.txt")] == b"hello\nworld"

        result = await _execute_custom_tool_call(
            tool,
            context_wrapper=context_wrapper,
            call_id="call_update",
            raw_input=(
                "*** Begin Patch\n"
                "*** Update File: notes.txt\n"
                "*** Move to: moved.txt\n"
                "@@\n"
                "-hello\n"
                "+hi\n"
                " world\n"
                "*** End Patch\n"
            ),
        )
        assert "Updated notes.txt" in result.output
        assert "Moved notes.txt to moved.txt" in result.output
        assert Path("/workspace/notes.txt") not in session.files
        assert session.files[Path("/workspace/moved.txt")] == b"hi\nworld"

        await _execute_custom_tool_call(
            tool,
            context_wrapper=context_wrapper,
            call_id="call_delete",
            raw_input="*** Begin Patch\n*** Delete File: moved.txt\n*** End Patch\n",
        )
        assert Path("/workspace/moved.txt") not in session.files


async def _execute_custom_tool_call(
    tool: SandboxApplyPatchTool,
    *,
    context_wrapper: RunContextWrapper[Any],
    raw_input: str,
    call_id: str = "call_apply",
) -> Any:
    result = await CustomToolAction.execute(
        agent=Agent(name="patcher", tools=[tool]),
        call=ToolRunCustom(
            custom_tool=tool,
            tool_call={
                "type": "custom_tool_call",
                "name": "apply_patch",
                "call_id": call_id,
                "input": raw_input,
            },
        ),
        hooks=RunHooks[Any](),
        context_wrapper=context_wrapper,
        config=RunConfig(),
    )
    return result
