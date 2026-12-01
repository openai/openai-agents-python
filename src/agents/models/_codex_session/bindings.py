"""Bind current SDK objects to one private native session."""

from __future__ import annotations

import asyncio
import inspect
import os
from collections.abc import Awaitable, Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from openai.types.responses import ResponseFunctionToolCall
from pydantic import TypeAdapter

from ..._redaction import current_redactor
from ..._tool_identity import get_explicit_function_tool_namespace
from ...agent import Agent
from ...exceptions import UserError
from ...model_settings import ModelSettings
from ...run_config import RunConfig
from ...run_context import RunContextWrapper
from ...run_internal.turn_preparation import get_model, get_model_settings
from ...tool import FunctionTool, WebSearchTool, invoke_function_tool
from ...tool_context import ToolContext
from ...util._approvals import evaluate_function_tool_approval
from .._codex_executor import Sandbox
from .._codex_inputs import prepare_dynamic_tools, sdk_tool_call
from ..codex import CodexProvider, _CodexModel, _remote_cwd_text, _settings
from .events import RunError, ToolError


@dataclass(frozen=True, kw_only=True)
class ApprovalRequest:
    kind: Literal["command", "patch", "permissions", "function_tool"]
    thread_id: str
    turn_id: str
    call_id: str
    details: dict[str, Any]


ApprovalHandler = Callable[[ApprovalRequest], bool | Awaitable[bool]]
_OUTPUT: TypeAdapter[Any] = TypeAdapter(Any)


async def _approve(handler: ApprovalHandler | None, request: ApprovalRequest) -> bool:
    if handler is None:
        return False
    try:
        answer: bool | Awaitable[bool]
        if inspect.iscoroutinefunction(handler):
            answer = handler(request)
        else:
            answer = await asyncio.to_thread(handler, request)
        if inspect.isawaitable(answer):
            answer = await answer
        if not isinstance(answer, bool):
            raise TypeError("Approval handler must return True or False.")
        return answer
    except Exception as exc:
        raise RunError("Application approval failed.", code="approval_error") from exc


def _output(success: bool, text: str) -> dict[str, Any]:
    return {"success": success, "contentItems": [{"type": "inputText", "text": text}]}


def _check_tool(tool: FunctionTool, expected_name: str | None = None) -> None:
    if (
        type(tool.is_enabled) is not bool
        or tool.tool_input_guardrails
        or tool.tool_output_guardrails
        or tool._is_agent_tool
        or tool._is_codex_tool
        or tool._mcp_tool_binding is not None
        or tool.defer_loading
        or get_explicit_function_tool_namespace(tool) is not None
        or tool.custom_data_extractor is not None
    ):
        raise UserError("Use Runner for this function tool's lifecycle or policy.")
    if expected_name is not None and (not tool.is_enabled or tool.name != expected_name):
        raise RunError("Function tool is unavailable.", code="tool_error")
    if not callable(tool.on_invoke_tool):
        raise UserError("A function tool must have a current handler.")


@dataclass(repr=False)
class Bindings:
    settings: dict[str, Any]
    tools: list[dict[str, Any]]
    instructions: str | None
    saved: dict[str, Any]
    _agent: Agent[Any]
    _functions: dict[str, FunctionTool]
    _handler: ApprovalHandler | None
    _locks: dict[str, asyncio.Lock] = field(default_factory=dict)

    async def respond(self, params: dict[str, Any]) -> dict[str, Any] | bool:
        request = ApprovalRequest(**params)
        if request.kind in ("command", "patch", "permissions"):
            (allowed,) = await asyncio.gather(_approve(self._handler, request))
            return allowed
        if request.kind != "function_tool":
            raise RunError("Unknown callback kind.", code="invalid_request")
        async with self._locks.setdefault(request.thread_id, asyncio.Lock()):
            return await self._invoke(request)

    async def _invoke(self, request: ApprovalRequest) -> dict[str, Any]:
        name = request.details["tool"]
        tool = self._functions.get(name)
        if tool is None or request.details.get("namespace"):
            raise RunError("Unknown function tool.", code="tool_error")
        _check_tool(tool, name)
        call = cast(
            ResponseFunctionToolCall,
            sdk_tool_call(
                {**request.details, "callId": request.call_id, "namespace": None}, {(None, name)}
            ),
        )
        context = RunContextWrapper(context=None)
        # Cancellation must win even if the approval handler catches it.
        (approval,) = await asyncio.gather(
            evaluate_function_tool_approval(tool, context, call.arguments, call.call_id)
        )
        if approval.outcome == "require_approval":
            (allowed,) = await asyncio.gather(_approve(self._handler, deepcopy(request)))
            if not allowed:
                return _output(False, "Rejected by application")
        approval.check_invocation(tool, call.arguments)
        _check_tool(tool, name)
        ctx = ToolContext.from_agent_context(context, call.call_id, call, self._agent)
        ctx._function_tool_arguments = approval.prepared
        try:
            result = await invoke_function_tool(
                function_tool=tool, context=ctx, arguments=call.arguments
            )
            return _output(
                True, result if isinstance(result, str) else _OUTPUT.dump_json(result).decode()
            )
        except Exception as exc:
            raise ToolError("Function tool failed.", tool_name=name, call_id=call.call_id) from exc
        finally:
            ctx._function_tool_arguments = None


def _web_settings(web: WebSearchTool) -> dict[str, Any]:
    if web.image_settings is not None:
        raise UserError("CodexProvider does not support web search image settings.")
    location = dict(web.user_location) if web.user_location is not None else None
    if location is not None and location.pop("type", "approximate") != "approximate":
        raise UserError("CodexProvider supports approximate web search locations.")
    return {
        "external_web_access": web.external_web_access,
        "search_context_size": web.search_context_size,
        "allowed_domains": web.filters.allowed_domains if web.filters else None,
        "user_location": location,
        "search_content_types": web.search_content_types,
    }


def _hook_config(hooks: dict[str, Any] | Sequence[dict[str, Any]] | None) -> dict[str, Any]:
    if not hooks:
        return {}
    if isinstance(hooks, dict):
        return deepcopy(hooks)
    config: dict[str, Any] = {}
    for hook in hooks:
        timeout = hook.get("timeout")
        if timeout is not None and (type(timeout) is not int or timeout <= 0):
            raise ValueError("Hook timeout must be a positive integer.")
        if not hook["command"].strip():
            raise ValueError("Hook command is required.")
        config.setdefault(hook["event"], []).append(
            {
                "matcher": hook.get("matcher"),
                "hooks": [{"type": "command", "command": hook["command"], "timeout": timeout}],
            }
        )
    return config


def _required(message: str) -> RunError:
    return RunError(message, code="session_bindings_required")


def _saved_agent(data: dict[str, Any]) -> Agent[Any]:
    # Only passive model settings can be reconstructed from a stored record.
    return Agent(
        name=data.get("name") or "agent",
        model=data.get("model"),
        instructions=data.get("instructions"),
        model_settings=ModelSettings(
            reasoning=data.get("reasoning"),
            verbosity=data.get("verbosity"),
            prompt_cache_key=data.get("prompt_cache_key"),
        ),
    )


def bind(
    agent: Agent[Any] | None,
    provider: CodexProvider,
    *,
    environment: Any = ...,
    approval_handler: ApprovalHandler | None = None,
    approval_policy: str | None = None,
    guardian: bool | None = None,
    subagents: bool | None = None,
    hooks: dict[str, Any] | Sequence[dict[str, Any]] | None = None,
    state: dict[str, Any] | None = None,
) -> Bindings:
    """Bind only the current application's authority, before opening the native root."""
    if type(provider) is not CodexProvider or provider._children is not None:
        raise UserError("Use an independent CodexProvider without a CodexChildren declaration.")
    prior = (state or {}).get("sdk_settings")
    required: set[str] = set()
    if prior is not None:
        if prior.get("version") != 1:
            raise _required("Unsupported saved session settings.")
        old = prior["agent"]
        if environment is ...:
            sandbox_id = prior.get("sandbox_id")
            if sandbox_id is not None:
                if not isinstance(sandbox_id, str):
                    raise _required("Invalid saved sandbox ID.")
                raise RunError(
                    f"Supply environment= for sandbox {sandbox_id!r}",
                    code="sandbox_unavailable",
                    details={
                        "sandbox_id": sandbox_id,
                        "workspace_directory": prior.get("workspace_directory"),
                    },
                )
            directory = prior.get("workspace_directory")
            if directory is not None:
                if directory != provider._cwd:
                    raise _required("Supply the current workspace environment.")
                # A matching path does not authorize changing the provider's selected executor.
            elif not prior.get("provider_environment"):
                environment = None
        if prior.get("needs_approval_handler") and approval_handler is None:
            raise _required("Supply approval_handler for this session.")
        if prior.get("needs_hooks") and not hooks:
            raise _required("Supply current hooks for this session.")
        if old.get("guardian") and guardian is None:
            raise _required("Supply the current guardian setting.")
        if old.get("subagents") and subagents is None:
            raise _required("Supply the current subagents setting.")
        if old.get("approval_policy") is not None and approval_policy is None:
            raise _required("Supply the current approval_policy.")
        required = {t["name"] for t in old["tools"] if t["type"] == "function"}
        if agent is None:
            if any(t["type"] == "web_search" for t in old["tools"]):
                raise _required("Supply an agent to authorize web search.")
            agent = _saved_agent(old)
    if agent is None:
        raise _required("Supply an agent for this session.")
    if (
        type(agent) is not Agent
        or agent.input_guardrails
        or agent.output_guardrails
        or agent.handoffs
        or agent.mcp_servers
        or agent.hooks is not None
        or agent.decisions is not None
        or agent.prompt is not None
        or agent.output_type not in (None, str)
        or agent.tool_use_behavior != "run_llm_again"
        or current_redactor() is not None
        or (agent.instructions is not None and not isinstance(agent.instructions, str))
    ):
        raise UserError("Use Runner for this agent's instructions, lifecycle or policy.")
    if approval_handler is not None and not callable(approval_handler):
        raise TypeError("approval_handler must be callable.")
    if any(value is not None and type(value) is not bool for value in (guardian, subagents)):
        raise ValueError("guardian and subagents must be booleans when supplied.")
    policy = approval_policy
    if policy is None:
        policy = "on-request" if guardian or approval_handler is not None else "never"
    if policy not in ("never", "on-request", "untrusted"):
        raise ValueError("Unknown approval policy.")
    run_config = RunConfig(model_provider=provider)
    selected = get_model(agent, run_config)
    if type(selected) is not _CodexModel or selected._provider is not provider:
        raise UserError("Use the same CodexProvider for this agent and session.")
    model = get_model_settings(agent, run_config, selected, has_tools=bool(agent.tools))
    effort, summary = _settings(model)
    if (
        model.timeout is not None
        or model.retry is not None
        or model.tool_choice == "required"
        or model.preserve_raw_usage
    ):
        raise UserError(
            "Use Runner for model timeouts, retries, raw usage or required tool choice."
        )
    functions: dict[str, FunctionTool] = {}
    web = None
    for tool in agent.tools:
        if isinstance(tool, FunctionTool):
            _check_tool(tool)
            if not tool.is_enabled:
                continue
            if tool.name in functions:
                raise UserError("CodexProvider requires unique SDK tool names.")
            functions[tool.name] = tool
        elif isinstance(tool, WebSearchTool) and web is None:
            web = _web_settings(tool)
        else:
            raise UserError("Use Runner for tools other than functions and a single web search.")
    missing = sorted(required - functions.keys())
    if missing:
        raise _required("Supply current function tools: " + ", ".join(missing))
    declarations, _ = prepare_dynamic_tools(list(functions.values()), [])
    live: dict[str, Any] = {
        "approval_policy": policy,
        "guardian": bool(guardian),
        "subagents": subagents,
        "hooks": _hook_config(hooks),
    }
    cwd_settings = provider._cwd_settings
    sandbox_id = directory = None
    if isinstance(environment, Sandbox):
        environment = {"sandbox": environment}
    if environment is not ...:
        if environment is not None:
            if set(environment) == {"workspace"}:
                directory = str(Path(environment["workspace"]).resolve())
                # Core reads JSON paths as UTF-8. Keep the caller's spelling for rebind.
                workspace = directory
                if os.name == "posix":
                    try:
                        workspace = os.fsencode(directory).decode("utf-8")
                    except UnicodeError:
                        raise ValueError("Local workspace path is not valid UTF-8.") from None
                environment = {"workspace": workspace}
            elif set(environment) == {"sandbox"}:
                box = environment["sandbox"]
                if not isinstance(box, Sandbox):
                    if not isinstance(box, dict) or box.keys() != {"id", "url", "cwd", "token"}:
                        raise ValueError("Supply a complete current sandbox binding.")
                    box = Sandbox(**box)
                sandbox_id, directory = box.id, os.fspath(box.cwd)
                # The explicit executor has its own cwd, independent of the provider's.
                cwd_settings = {}
                if os.name == "posix" and directory.startswith("/"):
                    try:
                        native = os.fsencode(directory)
                    except UnicodeEncodeError:
                        # A slash-prefixed UNC path can still be valid for a Windows executor.
                        native = b""
                    cwd_settings["requested_cwd"] = list(native)
                environment = {
                    "sandbox": {
                        "id": box.id,
                        "url": box.url,
                        "cwd": _remote_cwd_text(directory),
                        "token": box.token,
                    }
                }
            else:
                raise ValueError("Expected a workspace, sandbox, or None.")
        live["environment"] = environment
    settings = {
        **cwd_settings,
        "model": selected._name,
        "reasoning_effort": effort,
        "reasoning_summary": summary,
        "verbosity": model.verbosity,
        "prompt_cache_key": model.prompt_cache_key,
        "web_search": web,
        "_live_session": live,
    }
    saved_tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "name": declaration["name"],
            "description": declaration["description"],
            "parameters": deepcopy(declaration["inputSchema"]),
            "needs_approval": functions[declaration["name"]].needs_approval is not False,
        }
        for declaration in declarations
    ]
    if web is not None:
        saved_tools.append({"type": "web_search"})
    saved = {
        "version": 1,
        "agent": {
            "name": agent.name,
            "model": selected._name,
            "instructions": agent.instructions,
            "reasoning": model.reasoning.model_dump(exclude_none=True) if model.reasoning else None,
            "verbosity": model.verbosity,
            "prompt_cache_key": model.prompt_cache_key,
            "tools": saved_tools,
            "guardian": bool(guardian),
            "subagents": subagents,
            "approval_policy": approval_policy,
        },
        "needs_approval_handler": approval_handler is not None,
        "needs_hooks": bool(hooks),
        "sandbox_id": sandbox_id,
        "workspace_directory": directory,
        "provider_environment": environment is ...,
    }
    return Bindings(
        settings, declarations, agent.instructions, saved, agent, functions, approval_handler
    )
