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
    """Reusable configuration for an agent across turns and sessions.

    Workspace guidance is on by default. To keep the workspace and read only
    personal guidance, choose the sources when you create the agent.

    ```python
    import os
    from openai_agents.codex import Agent, LocalEnvironment

    agent = Agent(
        model=os.environ["OPENAI_MODEL"],
        load_user_instructions=True,
        load_project_instructions=False,
    )
    result = await agent.run("Describe this project.", environment=LocalEnvironment())
    ```

    File guidance is user context. `instructions` still controls the model's
    base prompt. File text can appear in the model request and saved history.
    Turning off a source stops new reads and leaves earlier history intact.
    """

    model: str | None = None
    """The model ID. Omit it only when `load_config=True` and a file supplies the model."""

    name: str | None = None
    """Deprecated. Omit `name` and keep any display label in your application."""

    instructions: str | None = None
    """Replace the model's Codex base prompt. Use `None` for the default or `""` to clear it."""

    load_user_instructions: bool = False
    """Read personal guidance when opening a session, even without a workspace.

    Codex uses the first nonempty `AGENTS.override.md` or `AGENTS.md` in
    `CODEX_HOME` (default `~/.codex`). It puts this before workspace guidance.
    """

    load_project_instructions: bool = True
    """Read workspace AGENTS.md files from the repository root to the working directory."""

    load_config: bool = False
    """Read optional `config.toml` defaults when opening a session.

    Codex reads the personal file under `CODEX_HOME` (default `~/.codex`).
    For a local workspace, it reads project `.codex/config.toml` only if
    the project is trusted. For example, the personal file can contain
    `[projects."/work/app"]` followed by `trust_level = "trusted"`.
    Without a trust entry, project guidance still loads. An explicit
    `"untrusted"` entry skips both project guidance and project settings.

    Python options override the file's model, reasoning effort and summary,
    and `agents.enabled`. The SDK also uses `project_doc_max_bytes`,
    `skills.include_instructions`, `skills.bundled.enabled` and personal
    `skills.config` rules. Other file settings cannot grant permissions,
    launch MCP servers or change the model endpoint. Choose the executor,
    tools, approvals and provider in Python.

    The SDK keeps a private runtime directory. Reopen stored sessions with
    `agent.session(...)` to authorize reading personal files again.
    """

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

    def __post_init__(self) -> None:
        if self.model is None and not self.load_config:
            raise TypeError("Agent requires model= unless load_config=True")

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
