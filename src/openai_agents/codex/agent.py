import inspect
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass, field
from os import PathLike
from types import EllipsisType
from typing import TYPE_CHECKING, Any, Literal, overload

from typing_extensions import deprecated as _deprecated

from openai_agents.codex.approvals import ApprovalHandler, ApprovalPolicy
from openai_agents.codex.environment import Environment
from openai_agents.codex.errors import EngineError, RunError
from openai_agents.codex.events import RunEvent, _drain, _turn_input
from openai_agents.codex.hooks import Hook
from openai_agents.codex.provider import ModelProvider
from openai_agents.codex.result import ConversationState, RunResult
from openai_agents.codex.sandbox import Sandbox
from openai_agents.codex.session import Session
from openai_agents.codex.store import ConversationStore, SessionStorage, _lock_conversation
from openai_agents.codex.stream import _next_turn_event, _turn_stream
from openai_agents.codex.tool import FunctionTool, Tool, function_tool

if TYPE_CHECKING:
    from openai_agents.experimental.durable import PausedAction, SQLiteModelSteps


@dataclass(frozen=True)
class _AgentToolHandler:
    default: Callable[[dict[str, Any]], str | Awaitable[str]]
    bind: Callable[[ModelProvider], FunctionTool]
    agent: "Agent | None" = field(default=None, repr=False)
    recoverable: bool = False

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
        tool.handler = _AgentToolHandler(
            tool._handler_for_call(None),
            bind,
            self,
            custom_output_extractor is None
            and (environment is ... or environment is None)
            and workspace is None
            and sandbox is None,
        )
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

        storage saves settled native checkpoints, not pending approvals or dispatch receipts.
        Use run(durable=..., operation_id=...) for recoverable direct function approvals.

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

    @overload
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
        durable: None = None,
        operation_id: None = None,
        approve: None = None,
    ) -> RunResult: ...

    @overload
    async def run(
        self,
        input: "str | PausedAction | None" = None,
        *,
        text: str | None = None,
        durable: "SQLiteModelSteps",
        operation_id: str | None = None,
        approve: bool | None = None,
        environment: None | EllipsisType = ...,
    ) -> "RunResult | PausedAction": ...

    async def run(
        self,
        input: "str | PausedAction | None" = None,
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
        durable: "SQLiteModelSteps | None" = None,
        operation_id: str | None = None,
        approve: bool | None = None,
    ) -> "RunResult | PausedAction":
        """Run one turn in a fresh session, optionally resuming from a snapshot or stored ID.

        With durable=SQLiteModelSteps, supply operation_id to journal a fresh text run.
        The result can be a PausedAction. Recreate the journal and agent on another worker,
        then call run(durable=journal, operation_id=...) to resume the operation.
        This can execute an unstarted saved grant after current policy review.
        Read an exact pending proposal without dispatch via journal.inspect_approval().
        Pass the PausedAction from run() to run(pending, durable=journal, approve=True or False).
        Approval still requires the current approval_handler and matching journal bindings.
        Native sessions, executors and streaming do not gain restartable approvals.

        The following arguments are deprecated.

        - `text=` → pass the prompt positionally or use `input=`.
        - `workspace=path` → use `environment=LocalEnvironment(workspace_directory=path)`.
        - `sandbox=box` → use `environment=box`.
        - `store=` and `conversation_id=` → start a session with `storage=`. To resume,
          pass `storage=`, the stored Codex `session_id=` and the current `environment=`.
        """
        run_steps = _model_steps.get()
        if durable is not None:
            from openai_agents.experimental.durable import PausedAction, SQLiteModelSteps

            if not isinstance(durable, SQLiteModelSteps):
                raise TypeError("durable requires SQLiteModelSteps")
            if (environment is not ... and environment is not None) or any(
                value is not None
                for value in (
                    workspace,
                    sandbox,
                    state,
                    storage,
                    session_id,
                    store,
                    conversation_id,
                    provider,
                )
            ):
                raise RunError(
                    "Durable Agent runs use the journal's provider and operation ID, "
                    "without native session storage, an executor or a model-step scope",
                    code="unsupported_step",
                )
            if isinstance(input, PausedAction):
                if text is not None:
                    raise TypeError("Pass either a PausedAction or text")
                operation = input.call.operation_id
                if operation is None or input.call.action_id is None:
                    raise ValueError("The pending action has no durable identity")
                if operation_id is not None and operation_id != operation:
                    raise ValueError("operation_id does not match the pending action")
                if approve is None:
                    return await durable.resume(self, operation_id=operation)
                return await durable.resume(
                    self,
                    operation_id=operation,
                    action_id=input.call.action_id,
                    version=input.version,
                    approve=approve,
                )
            if approve is not None:
                raise TypeError("Supply the exact PausedAction to approve or reject it")
            if operation_id is None:
                raise ValueError("Supply operation_id for a durable Agent run")
            if input is None and text is None:
                return await durable.resume(self, operation_id=operation_id)
            return await durable.start(self, _turn_input(input, text), operation_id=operation_id)
        if operation_id is not None or approve is not None:
            raise TypeError("operation_id and approve require durable=")
        if input is not None and not isinstance(input, str):
            raise TypeError("Resuming a PausedAction requires durable=")
        text = _turn_input(input, text)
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
