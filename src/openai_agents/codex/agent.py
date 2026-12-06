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
from openai_agents.codex.limits import RunLimits
from openai_agents.codex.provider import ModelProvider
from openai_agents.codex.result import ConversationState, RunResult
from openai_agents.codex.sandbox import Sandbox
from openai_agents.codex.session import Session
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

    limits: RunLimits | dict[str, Any] | None = None
    """Native compaction controls. Omission disables automatic compaction on new sessions.

    On resume, omission retains saved controls; explicit RunLimits replaces them.
    """

    should_trigger_compaction: Callable[[ConversationState], bool | Awaitable[bool]] | None = None
    """Opt into an application decision after each successfully committed user turn.

    The callback receives a copy of the committed snapshot. Return True to compact
    before the turn returns its result. Return False to keep the history intact.
    The SDK disables native automatic compaction when you omit limits. If you pass
    limits, set auto_compact=False so the runtime cannot bypass your decision.

    Manual compact() also checks this callback and any predicate you supply,
    unless you pass force=True. The SDK never saves callbacks. Provide the
    callback again when you resume the session.

    For example, compact after the application counts ten history items::

        agent = Agent(
            model="gpt-5.4",
            should_trigger_compaction=lambda state: len(state["items"]) >= 10,
        )
        result = await agent.run("Remember these facts.")

    The SDK evaluates this decision between turns. During automatic evaluation,
    a callback failure raises RunError with code="compaction_decision_failed"
    before any compaction request. Async callbacks must cooperate with cancellation.
    Use Agent.run, Agent.stream or agent.session(); deprecated Engine calls and
    model-step workflows do not support this callback. Legacy store/conversation_id
    calls do not support it; use storage/session_id so the user turn commits first.
    """

    def __post_init__(self) -> None:
        if isinstance(self.limits, dict):
            self.limits = RunLimits(**self.limits)
        if self.limits is not None and not isinstance(self.limits, RunLimits):
            raise TypeError("limits requires RunLimits or its dictionary fields")
        if self.should_trigger_compaction is not None:
            if not callable(self.should_trigger_compaction):
                raise TypeError("should_trigger_compaction requires a callable")
            if self.limits is not None and self.limits.auto_compact:
                raise ValueError("Disable native auto_compact when using should_trigger_compaction")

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
    ) -> Session:
        """Open a conversation for multiple turns with `async with`.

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
    ) -> RunResult:
        """Run one turn in a fresh session, optionally resuming from a snapshot or stored ID.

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
            if self.limits is not None or self.should_trigger_compaction is not None:
                raise RunError(
                    "Model steps cannot honor native session compaction; use agent.session instead",
                    code="unsupported_compaction",
                )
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
        if (
            self.should_trigger_compaction is not None
            and store is not None
            and conversation_id is not None
        ):
            raise RunError(
                "Automatic compaction requires storage/session_id instead of store/conversation_id",
                code="unsupported_compaction",
            )
        result = None
        try:
            async with (
                _lock_conversation(store, conversation_id, state) as conversation,
                self.session(
                    environment=environment,
                    workspace=workspace,
                    sandbox=sandbox,
                    state=conversation.state,
                    storage=storage,
                    session_id=session_id,
                    provider=provider,
                ) as session,
                aclosing(session.stream(text)) as events,
            ):
                while True:
                    event = await _next_turn_event(events)
                    if isinstance(event, (RunResult, RunError)):
                        result = event
                        break
                    yield event
                conversation.state = result.state
                if conversation_id is not None and result.state is not None:
                    result.state["session_id"] = conversation_id
        except Exception as error:
            if isinstance(result, RunError):
                raise error from result
            raise
        if isinstance(result, RunError):
            raise result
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
            store=store,
            conversation_id=conversation_id,
        )
