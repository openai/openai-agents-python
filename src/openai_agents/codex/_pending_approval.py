"""Explicit recovery of one application approval with current local tool bindings."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from openai_agents.codex.approvals import ApprovalRequest
from openai_agents.codex.errors import RunError
from openai_agents.codex.provider import (
    CallbackProvider,
    ChatGPTProvider,
    ResponsesProvider,
    _provider,
)
from openai_agents.codex.result import ConversationState
from openai_agents.codex.tool import FunctionTool

if TYPE_CHECKING:
    from os import PathLike

    from openai_agents.codex.agent import Agent
    from openai_agents.codex.store import SessionStorage

_POLICIES = ("input_transform", "input_guardrail", "output_transform", "output_guardrail")


def _plain_json(value: Any) -> bool:
    """Only these types survive a JSON round trip without a Python decoder."""
    if type(value) is dict:
        return all(type(k) is str and _plain_json(v) for k, v in value.items())
    if type(value) is list:
        return all(_plain_json(v) for v in value)
    return value is None or type(value) in (str, bool, int, float)


def declaration(tool: FunctionTool, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Capture declared operation semantics without serializing live callbacks."""
    from openai_agents.codex.engine import _model_parameters

    result = {
        "name": tool.name,
        "description": tool.description,
        "parameters": deepcopy(_model_parameters(tool)),
        "needs_approval": tool.needs_approval,
        "approval_revision": tool.approval_revision,
        "defer_loading": tool.defer_loading,
        "policies": {field: getattr(tool, field) is not None for field in _POLICIES},
        "policy_timeout": tool.policy_timeout,
    }
    if tool.direct_only:
        result["direct_only"] = True
    if arguments is not None and not _plain_json(arguments):
        # A restarted worker cannot bind the original Python values. Keep this
        # requirement in the declaration so even older readers cannot approve.
        result["requires_live_arguments"] = True
    return result


def _stale() -> RunError:
    return RunError("No matching pending application approval", code="approval_recovery_stale")


def _pending_call(
    state: ConversationState | None, session_id: str, turn_id: str, call_id: str, *, dispatch: bool
) -> tuple[dict[str, Any], ApprovalRequest]:
    from openai_agents.codex._recovery import _read, check_unknown
    from openai_agents.codex.engine import _native

    if state is None or state.session_id != session_id:
        raise _stale()
    # Another uncertain effect blocks dispatch, but never a refusal of this pending call.
    recovery = check_unknown(state) if dispatch else _read(state)
    if recovery is None or recovery["turn_id"] != turn_id:
        raise _stale()
    call = recovery["calls"].get(call_id)
    if call is None or "approval" not in call:
        raise _stale()
    # Cross-check the original call and the saved review against native history.
    request = ApprovalRequest(
        **json.loads(_native().pending_tool_call(state.to_json(), turn_id, call_id))
    )
    return call, request


async def resume(
    agent: Agent,
    session_id: str,
    storage: SessionStorage,
    turn_id: str,
    call_id: str,
    provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None,
    codex_home: str | PathLike[str] | None,
) -> bool:
    from openai_agents.codex._recovery import version_for
    from openai_agents.codex._settings import SessionSettings
    from openai_agents.codex.agent import _AgentToolHandler
    from openai_agents.codex.engine import (
        _Callbacks,
        _prepare_session,
        _resolve_codex_home,
        _TurnControl,
    )
    from openai_agents.codex.sqlite import SQLiteSessionStorage, _Checkpoint
    from openai_agents.codex.store import _validate_id

    for value in (session_id, turn_id, call_id):
        _validate_id(value)
    if not isinstance(storage, SQLiteSessionStorage) or not storage.checkpoint_during_turn:
        raise RunError(
            "Approval recovery requires SQLite turn checkpoints", code="unsupported_checkpoint_mode"
        )
    if (
        agent.tool_mode != "direct"
        or agent.subagents is not False
        or agent.handoffs
        or agent.guardian
        or any(not isinstance(tool, FunctionTool) for tool in agent.tools)
    ):
        raise RunError(
            "Approval recovery requires direct local functions", code="unsupported_checkpoint_mode"
        )
    provider = _provider(agent.provider if agent.provider is not None else provider)
    home = None if codex_home is None else await asyncio.to_thread(_resolve_codex_home, codex_home)
    async with storage.lock(session_id) as record:
        assert isinstance(record, _Checkpoint)
        state = record.state
        call, request = _pending_call(state, session_id, turn_id, call_id, dispatch=True)
        assert state is not None
        if call["approval"]["declaration"].get("requires_live_arguments"):
            raise RunError(
                "The saved arguments lost their Python types. Use storage.deny_approval() "
                "to reject the call.",
                code="approval_bindings_changed",
            )
        # Bind policies and handlers from the current application, never saved callbacks.
        settings = SessionSettings.read(state["sdk_settings"])
        if settings.version != state["sdk_recovery"]["state_version"]:
            raise RunError("Invalid policy snapshot", code="invalid_state")
        settings.require_no_executor()
        settings.bind(agent, interrupted=True)
        _, functions = _prepare_session(agent, None, None)
        tool = functions.get(call["name"])
        if (
            tool is None
            or tool.handler is None
            or not tool.needs_approval
            or not tool.approval_revision
            or agent.approval_handler is None
            or declaration(tool) != call["approval"]["declaration"]
        ):
            raise RunError(
                "The tool or approver changed. Use storage.deny_approval() to reject the call.",
                code="approval_bindings_changed",
            )
        # Bind this invocation's handler and policy references across awaits. The
        # reusable Agent remains the authority for revocation before dispatch.
        source_handler = tool.handler
        bound_tool = replace(tool)
        if isinstance(source_handler, _AgentToolHandler):
            settings.require_model_bindings(provider, home)
            bound_tool.handler = source_handler.bind(provider, home)._handler_for_call(None)
        functions = {**functions, tool.name: bound_tool}
        approver = agent.approval_handler
        control = _TurnControl()

        def approval_current() -> bool:
            return (
                agent.approval_handler is approver
                and any(candidate is tool for candidate in agent.tools)
                and tool.handler is source_handler
                and all(getattr(tool, p) is getattr(bound_tool, p) for p in _POLICIES)
                and declaration(tool) == call["approval"]["declaration"]
            )

        async def checkpoint(
            proposed: ApprovalRequest, arguments: dict[str, Any], output: dict[str, Any] | None
        ) -> None:
            assert record.state is not None
            updated = ConversationState(deepcopy(record.state))
            pending = updated["sdk_recovery"]["calls"][call_id]
            if proposed.call_id != call_id or proposed.turn_id != turn_id:
                raise _stale()
            if output is None:
                if (
                    "approval" not in pending
                    or "output" in pending
                    or arguments != pending["arguments"]
                ):
                    raise RunError(
                        "Pending approval bindings changed", code="approval_bindings_changed"
                    )
                del pending["approval"]
            else:
                pending.pop("approval", None)
                pending["output"] = deepcopy(output)
            updated["version"] = version_for(updated["sdk_recovery"]["calls"])
            await record.checkpoint(updated)

        control.checkpoint = checkpoint
        callbacks = _Callbacks(functions, approver, agent, {}, None, None, None)
        output = await control.resume_approval(callbacks, request, approval_current)
        return output["success"] is True
