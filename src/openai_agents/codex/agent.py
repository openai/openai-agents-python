import inspect
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass, field
from os import PathLike
from types import EllipsisType
from typing import Any, Literal

from typing_extensions import deprecated as _deprecated

from openai_agents.codex.approvals import ApprovalHandler, ApprovalPolicy
from openai_agents.codex.environment import Environment
from openai_agents.codex.errors import EngineError, RunError
from openai_agents.codex.events import RunEvent, _drain, _turn_input
from openai_agents.codex.hooks import Hook
from openai_agents.codex.messages import InputCheck
from openai_agents.codex.provider import ModelProvider
from openai_agents.codex.result import ConversationState, RunResult
from openai_agents.codex.sandbox import Sandbox
from openai_agents.codex.session import Session, _approve_input, _require_input_checks
from openai_agents.codex.store import ConversationStore, SessionStorage, _lock_conversation
from openai_agents.codex.stream import _next_turn_event, _turn_stream
from openai_agents.codex.tool import FunctionTool, Tool, function_tool


@dataclass(frozen=True)
class _AgentToolHandler:
    default: Callable[[dict[str, Any]], str | Awaitable[str]]
    bind: Callable[[ModelProvider], FunctionTool]

    def __call__(self, arguments: dict[str, Any]) -> str | Awaitable[str]:
        return self.default(arguments)


@dataclass(kw_only=True)
class Reasoning:
    """Settings for the model's reasoning effort and summary."""

    effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | None = None
    summary: Literal["auto", "concise", "detailed"] | None = None


@dataclass(kw_only=True)
class Agent:
    """Reusable configuration for an agent across turns and sessions."""

    model: str
    """The model ID to use for inference."""

    name: str | None = None
    """Deprecated. Omit `name` and keep any display label in your application."""

    instructions: str | None = None
    """Replace the model's Codex base prompt. Use `None` for the default or `""` to clear it."""

    tools: list[Tool] = field(default_factory=list)
    """Tools to make available alongside the harness's default tools."""

    reasoning: Reasoning | None = None
    """Overrides for the model's reasoning settings."""

    hooks: list[Hook] = field(default_factory=list)
    """Codex command hooks to run on the selected executor."""

    approval_policy: ApprovalPolicy | None = None
    """When Codex asks for review. Defaults to on-request with a reviewer, never otherwise."""

    guardian: bool = False
    """Use Codex Guardian for native actions eligible for automatic review."""

    approval_handler: ApprovalHandler | None = None
    """Decide application approval requests. Return True to approve, False to reject."""

    subagents: bool | None = None
    """Set True to enable Codex collaboration, False to disable it, or use the model default."""

    instructions_mode: Literal["custom", "codex"] = "custom"
    """Set `"codex"` to append `instructions` to the default prompt with its generic agent identity.

    Codex supplies separate permission and skill messages in either mode.
    """

    input_check: InputCheck | None = None
    """Require True before submitting each new text input, including on resume.

    Errors, invalid replies and a 30-second timeout reject input before submission or saving.

    Configure required checks in trusted application code on every resume. Authenticate
    client-supplied state before use. A snapshot cannot prove which checks your app requires.
    Native subagent collaboration does not use Python destination checks.
    """

    def as_tool(
        self,
        tool_name: str,
        tool_description: str,
        *,
        needs_approval: bool = False,
        environment: Environment | EllipsisType = ...,
        workspace: str | PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        custom_output_extractor: Callable[[RunResult], str | Awaitable[str]] | None = None,
    ) -> FunctionTool:
        """Expose this agent as a returning tool with one string `input` argument.

        Each invocation uses a fresh conversation and closes its session before returning.

        The child uses the calling session's model provider, this agent's configuration,
        and the environment supplied here.

        Manager history, executors, and approvals are not inherited or granted by model arguments.

        Return final text by default; a missing final message raises EngineError.

        A trusted output extractor can inspect the completed result and validate its returned text.

        Errors and cancellation follow the function-tool and agent run lifecycle.

        The application owns durable nested resume, execution limits, and completion verification.

        `workspace=path` and `sandbox=box` are deprecated. Use
        `environment=LocalEnvironment(workspace_directory=path)` or `environment=box`.
        """

        def bind(provider: ModelProvider | None) -> FunctionTool:
            @function_tool(
                name_override=tool_name,
                description_override=tool_description,
                needs_approval=needs_approval,
            )
            async def run_agent(input: str) -> str:
                result = await Runner.run(
                    self,
                    input,
                    environment=environment,
                    workspace=workspace,
                    sandbox=sandbox,
                    provider=provider,
                )
                if custom_output_extractor is not None:
                    output = custom_output_extractor(result)
                    if inspect.isawaitable(output):
                        return await output
                    return output
                if result.final_output is None:
                    raise EngineError("Agent tool completed without a final message")
                return result.final_output

            return run_agent

        tool = bind(None)
        tool.handler = _AgentToolHandler(tool._handler_for_call(None), bind)
        return tool

    def session(
        self,
        *,
        environment: Environment | EllipsisType = ...,
        workspace: str | PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        state: ConversationState | None = None,
        storage: SessionStorage | None = None,
        session_id: str | None = None,
        provider: ModelProvider | None = None,
        input_check: InputCheck | None = None,
    ) -> Session:
        """Open a conversation for multiple turns with `async with`.

        input_check adds a required check on every turn. Rebind it when reopening the session.

        `workspace=path` and `sandbox=box` are deprecated. Use
        `environment=LocalEnvironment(workspace_directory=path)` or `environment=box`.
        """
        return Session(
            self,
            environment=environment,
            workspace=workspace,
            sandbox=sandbox,
            state=state,
            storage=storage,
            session_id=session_id,
            provider=provider,
            input_check=input_check,
        )

    async def run(
        self,
        input: str | None = None,
        *,
        text: str | None = None,
        environment: Environment | EllipsisType = ...,
        workspace: str | PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        state: ConversationState | None = None,
        storage: SessionStorage | None = None,
        session_id: str | None = None,
        store: ConversationStore | None = None,
        conversation_id: str | None = None,
        provider: ModelProvider | None = None,
        input_check: InputCheck | None = None,
    ) -> RunResult:
        """Run one turn in a fresh session, optionally resuming from a snapshot or stored ID.

        input_check adds a required check to Agent.input_check for this run.

        Both checks must return True before submission. Rebind the run check on resume.

        The following arguments are deprecated.

        - `text=` → pass the prompt positionally or use `input=`.
        - `workspace=path` → use `environment=LocalEnvironment(workspace_directory=path)`.
        - `sandbox=box` → use `environment=box`.
        - `store=` and `conversation_id=` → start a session with `storage=`. To resume,
          pass `storage=`, the stored Codex `session_id=` and the current `environment=`.
        """
        text = _turn_input(input, text)
        run_steps = _model_steps.get()
        if run_steps is not None:
            options = (
                workspace,
                sandbox,
                state,
                storage,
                session_id,
                store,
                conversation_id,
                provider,
            )
            if (environment is not ... and environment is not None) or any(
                value is not None for value in options
            ):
                raise RunError(
                    "Model steps require a fresh conversation without storage or an executor",
                    code="unsupported_step",
                )
            if self.input_check is not None or input_check is not None:
                raise RunError("Model steps do not support input checks", code="unsupported_step")
            return await run_steps(self, text)
        return await _drain(
            self.stream(
                text,
                environment=environment,
                workspace=workspace,
                sandbox=sandbox,
                state=state,
                storage=storage,
                session_id=session_id,
                provider=provider,
                input_check=input_check,
                store=store,
                conversation_id=conversation_id,
            )
        )

    @_turn_stream
    async def stream(
        self,
        input: str | None = None,
        *,
        text: str | None = None,
        environment: Environment | EllipsisType = ...,
        workspace: str | PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        state: ConversationState | None = None,
        storage: SessionStorage | None = None,
        session_id: str | None = None,
        store: ConversationStore | None = None,
        conversation_id: str | None = None,
        provider: ModelProvider | None = None,
        input_check: InputCheck | None = None,
    ) -> AsyncGenerator[RunEvent, None]:
        """Yield live events, then the result after shutdown and any store commit.

        The following arguments are deprecated.

        - `text=` → pass the prompt positionally or use `input=`.
        - `workspace=path` → use `environment=LocalEnvironment(workspace_directory=path)`.
        - `sandbox=box` → use `environment=box`.
        - `store=` and `conversation_id=` → start a session with `storage=`. To resume,
          pass `storage=`, the stored Codex `session_id=` and the current `environment=`.
        """
        text = _turn_input(input, text)
        if store is not None and storage is not None:
            raise ValueError("Pass either store or storage")
        if not isinstance(text, str) or not text.strip():
            raise RunError("Turn input is required", code="invalid_input")
        checks = tuple(check for check in (self.input_check, input_check) if check is not None)
        if any(not callable(check) for check in checks):
            raise TypeError("input_check requires a callable")
        await _approve_input(text, checks)
        _require_input_checks(
            checks, tuple(check for check in (self.input_check, input_check) if check is not None)
        )
        result = None
        try:
            async with _lock_conversation(store, conversation_id, state) as conversation:
                session = self.session(
                    environment=environment,
                    workspace=workspace,
                    sandbox=sandbox,
                    state=conversation.state,
                    storage=storage,
                    session_id=session_id,
                    provider=provider,
                    input_check=input_check,
                )
                _require_input_checks(checks, session._input_checks())
                # Reuse this invocation's approval; the session rechecks it before dispatch.
                session._initial_check = (checks, text)
                try:
                    async with session, aclosing(session.stream(text)) as events:
                        while True:
                            event = await _next_turn_event(events)
                            if isinstance(event, (RunResult, RunError)):
                                result = event
                                break
                            yield event
                        conversation.state = result.state
                        if conversation_id is not None and result.state is not None:
                            result.state["session_id"] = conversation_id
                finally:
                    session._initial_check = None
        except Exception as error:
            if isinstance(result, RunError):
                raise error from result
            raise
        if isinstance(result, RunError):
            raise result
        if result is None:
            raise EngineError("Stream ended before the result")
        yield result


_model_steps: ContextVar[Callable[[Agent, str], Awaitable[RunResult]] | None] = ContextVar(
    "codex_model_steps", default=None
)


@_deprecated("Use await agent.run(prompt).", category=None)
class Runner:
    """Deprecated. Use `await agent.run(prompt)` for a Codex turn."""

    @staticmethod
    async def run(
        agent: Agent,
        input: str | None = None,
        *,
        text: str | None = None,
        environment: Environment | EllipsisType = ...,
        workspace: str | PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        state: ConversationState | None = None,
        storage: SessionStorage | None = None,
        session_id: str | None = None,
        store: ConversationStore | None = None,
        conversation_id: str | None = None,
        provider: ModelProvider | None = None,
        input_check: InputCheck | None = None,
    ) -> RunResult:
        """Deprecated. Use `await agent.run(prompt)` and see `Agent.run` for keyword migrations."""
        if not isinstance(agent, Agent):
            raise TypeError("Use openai_agents.classic.Runner for Classic agents")
        return await agent.run(
            input,
            text=text,
            environment=environment,
            workspace=workspace,
            sandbox=sandbox,
            state=state,
            storage=storage,
            session_id=session_id,
            provider=provider,
            input_check=input_check,
            store=store,
            conversation_id=conversation_id,
        )
