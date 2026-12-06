import asyncio
import inspect
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass, field
from os import PathLike
from types import EllipsisType
from typing import Annotated, Any, Literal

from pydantic import Field, GetPydanticSchema
from pydantic_core import core_schema
from typing_extensions import deprecated as _deprecated

from openai_agents.codex.approvals import ApprovalHandler, ApprovalPolicy
from openai_agents.codex.environment import Environment
from openai_agents.codex.errors import EngineError, RunError, _CallbackCancelled
from openai_agents.codex.events import RunEvent, _drain, _turn_input
from openai_agents.codex.hooks import Hook
from openai_agents.codex.provider import ClassicProvider, Provider, _provider
from openai_agents.codex.result import ConversationState, RunResult
from openai_agents.codex.sandbox import Sandbox
from openai_agents.codex.session import Session
from openai_agents.codex.store import ConversationStore, SessionStorage, _lock_conversation
from openai_agents.codex.stream import _next_turn_event, _turn_stream
from openai_agents.codex.tool import FunctionTool, Tool, function_tool


@dataclass(frozen=True)
class _AgentToolHandler:
    default: Callable[[dict[str, Any]], str | Awaitable[str]]
    bind: Callable[[Provider], FunctionTool]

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

    provider: Annotated[
        Provider | None,
        GetPydanticSchema(
            lambda _source, _handler: core_schema.no_info_plain_validator_function(
                _provider, json_schema_input_schema=core_schema.none_schema()
            )
        ),
        Field(exclude=True),
    ] = field(default=None, repr=False)
    """Caller-owned default model provider. A non-None per-call provider overrides it.

    Omission or provider=None uses this default. Live providers are excluded from
    saved settings and repr; rebind the matching provider when restoring state.
    """

    def __post_init__(self) -> None:
        _provider(self.provider)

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

        The child uses its configured provider, or inherits the calling session's
        provider when unconfigured. It uses this agent's configuration and the
        environment supplied here.

        Manager history, executors, and approvals are not inherited or granted by model arguments.

        Return final text by default; a missing final message raises EngineError.

        A trusted output extractor can inspect the completed result and validate its returned text.

        Errors and cancellation follow the function-tool and agent run lifecycle.

        The application owns durable nested resume, execution limits, and completion verification.

        `workspace=path` and `sandbox=box` are deprecated. Use
        `environment=LocalEnvironment(workspace_directory=path)` or `environment=box`.
        """

        def bind(provider: Provider | None) -> FunctionTool:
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
                    provider=self.provider if self.provider is not None else provider,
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
        provider: Provider | None = None,
    ) -> Session:
        """Open a conversation for multiple turns with `async with`.

        A non-None provider overrides this Agent's default for this session.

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
        provider: Provider | None = None,
    ) -> RunResult:
        """Run one turn in a fresh session, optionally resuming from a snapshot or stored ID.

        A non-None provider overrides this Agent's default for this call.

        The following arguments are deprecated.

        - `text=` → pass the prompt positionally or use `input=`.
        - `workspace=path` → use `environment=LocalEnvironment(workspace_directory=path)`.
        - `sandbox=box` → use `environment=box`.
        - `store=` and `conversation_id=` → start a session with `storage=`. To resume,
          pass `storage=`, the stored Codex `session_id=` and the current `environment=`.
        """
        text = _turn_input(input, text)
        provider = _provider(provider if provider is not None else self.provider)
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
        provider: Provider | None = None,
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
        provider = _provider(provider if provider is not None else self.provider)
        if store is not None and storage is not None:
            raise ValueError("Pass either store or storage")
        if (
            isinstance(provider, ClassicProvider)
            and store is not None
            and conversation_id is not None
        ):
            if state is not None:
                raise ValueError("Pass either state or a stored conversation ID")
            session = self.session(
                environment=environment,
                workspace=workspace,
                sandbox=sandbox,
                session_id=session_id,
                provider=provider,
            )
            async with aclosing(
                session._consume_turn(text, session._stored_turn(store, conversation_id))
            ) as stored_events:
                async for stored_event in stored_events:
                    yield stored_event
            return
        result = None
        closing = False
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
            ):
                previous = session._retired_calls()
                try:
                    async with aclosing(session.stream(text)) as events:
                        while True:
                            event = await _next_turn_event(events)
                            if isinstance(event, (RunResult, RunError, _CallbackCancelled)):
                                result = event
                                break
                            yield event
                except (asyncio.CancelledError, GeneratorExit) as stop:
                    # Closing the inner stream waits for the reader's final checkpoint.
                    # Commit any newly consumed call to the outer store before unwinding.
                    if not session._retired_calls().difference(previous):
                        raise
                    checkpoint = session.snapshot()
                    assert checkpoint is not None
                    result = _CallbackCancelled(checkpoint)
                    closing = isinstance(stop, GeneratorExit)
                conversation.state = result.state
                if conversation_id is not None and result.state is not None:
                    result.state["session_id"] = conversation_id
        except Exception as error:
            if isinstance(result, (RunError, _CallbackCancelled)):
                raise error from result
            raise
        if closing:
            return
        if isinstance(result, (RunError, _CallbackCancelled)):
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
        provider: Provider | None = None,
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
