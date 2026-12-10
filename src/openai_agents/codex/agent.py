import inspect
import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass, field
from os import PathLike
from pathlib import Path
from types import EllipsisType
from typing import Any, ClassVar, Literal

from pydantic import AliasChoices
from typing_extensions import deprecated as _deprecated

from openai_agents.codex import model_input
from openai_agents.codex._structured_output import OutputType
from openai_agents.codex.approvals import ApprovalHandler, ApprovalPolicy
from openai_agents.codex.audio import WavInput
from openai_agents.codex.environment import Environment
from openai_agents.codex.errors import (
    _DEFAULT_MAX_TURNS,
    EngineError,
    RunError,
    _validate_max_turns,
)
from openai_agents.codex.events import RunEvent, _drain, _turn_input
from openai_agents.codex.hooks import Hook, RunHooks
from openai_agents.codex.input_guardrail import UserInputGuardrail
from openai_agents.codex.output_guardrail import FinalOutputGuardrail
from openai_agents.codex.provider import CallbackProvider, ChatGPTProvider, ResponsesProvider
from openai_agents.codex.result import ConversationState, RunResult
from openai_agents.codex.sandbox import Sandbox
from openai_agents.codex.session import Session
from openai_agents.codex.skills import Skill
from openai_agents.codex.store import ConversationStore, SessionStorage, _lock_conversation
from openai_agents.codex.stream import _next_turn_event, _turn_stream
from openai_agents.codex.tool import FunctionTool, Tool, function_tool


@dataclass(frozen=True)
class _AgentToolHandler:
    default: Callable[[dict[str, Any]], str | Awaitable[str]]
    bind: Callable[
        [ResponsesProvider | CallbackProvider | ChatGPTProvider | None, str | None], FunctionTool
    ]
    model_step_agent: "Agent | None" = field(repr=False)

    def __call__(self, arguments: dict[str, Any]) -> str | Awaitable[str]:
        return self.default(arguments)


@dataclass(kw_only=True)
class Reasoning:
    """Settings for the model's reasoning effort and summary."""

    effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | None = None
    summary: Literal["auto", "concise", "detailed"] | None = None


@dataclass(kw_only=True)
class SubagentRole:
    """Trusted instructions and model settings for a named native specialist.

    Register with `Agent(subagent_roles={"forecast": role}, subagents=True, model="test")`.
    Specialists inherit the parent's tools, provider and permissions.
    Instructions can appear in model requests and saved conversation history.
    """

    __pydantic_config__: ClassVar[dict[str, Any]] = {"extra": "forbid"}

    description: str
    instructions: str | None = None
    model: str | None = None
    reasoning: Reasoning | None = None

    @classmethod
    def from_file(cls, path: str | PathLike[str]) -> "SubagentRole":
        """Load trusted role settings from a JSON file.

        The file accepts description, instructions, model and reasoning.
        Loading project settings never loads role files. Read only files controlled
        by your application. Their instructions become trusted developer guidance.
        Tool, executor, provider and credential settings are rejected.
        """
        return _read_subagent_role(_load_role_json(Path(path)))


def _load_role_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as file:
        try:
            return json.load(file)
        except UnicodeDecodeError:
            message = "Subagent role file must contain valid UTF-8."
        except json.JSONDecodeError as error:
            message = (
                f"Invalid JSON in subagent role file at line {error.lineno}, column {error.colno}."
            )
        except (ValueError, RecursionError):
            message = "Subagent role file exceeds a JSON decoder limit."
    # Decoders retain the input. Keep their errors out of the exception chain.
    raise ValueError(message)


def _read_subagent_role(value: Any) -> SubagentRole:
    from pydantic import TypeAdapter, ValidationError

    if (
        isinstance(value, dict)
        and isinstance(value.get("reasoning"), dict)
        and value["reasoning"].keys() - {"effort", "summary"}
    ):
        message = "Role reasoning accepts only effort and summary"
    else:
        try:
            return TypeAdapter(SubagentRole).validate_python(value)
        except ValidationError:
            message = (
                "Invalid subagent role. Use description, instructions, model and reasoning only."
            )
    # Keep rejected settings out of both traceback locals and the exception chain.
    del value
    raise ValueError(message)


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
    """A handoff target needs a name. Other agents can omit it."""

    handoffs: list["Agent"] = field(default_factory=list)
    """Agents the model can transfer this conversation to.

    Each named target adds a `transfer_to_<name>` tool. The target gets the
    history, uses its own model, instructions and tools, and stays active in
    the live session. It uses its provider override or the session default.
    It shares the environment.
    Supply the active agent again to restore its tools or handoffs from storage.
    The first valid handoff in a batch takes effect after the batch finishes.
    Only the main agent can transfer. Close native subagents first.
    Use `as_tool()` when a specialist should return control to the caller.
    """

    handoff_history: Literal["all", "messages"] = "all"
    """Choose the context received when another agent hands off to this agent.

    The default, `"all"`, preserves reasoning and tool exchanges. `"messages"`
    starts the receiver from the current user and assistant messages, plus
    trusted runtime guidance. It excludes reasoning, tool calls and results,
    and opaque compaction items together. Tool-derived facts survive only
    when a visible message contains them. The receiver uses its own instructions
    and tools. This applies at each incoming handoff, including a return handoff;
    it does not affect ordinary turns or redact saved audit history. Messages-only
    handoffs cannot enter or leave an agent that uses Guardian.
    """

    instructions: str | None = None
    """Replace the model's Codex base prompt. Use `None` for the default or `""` to clear it."""

    load_user_instructions: bool = False
    """Read personal guidance when opening a session, even without a workspace.

    Codex uses the first nonempty `AGENTS.override.md` or `AGENTS.md` in
    the session's `codex_home`, or `CODEX_HOME` (default `~/.codex`) when
    omitted. It puts this before workspace guidance.
    """

    load_project_instructions: bool = True
    """Read workspace AGENTS.md files from the repository root to the working directory."""

    load_config: bool = False
    """Read optional `config.toml` defaults when opening a session.

    Codex reads the personal file in the session's `codex_home`, or
    `CODEX_HOME` (default `~/.codex`) when omitted.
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

    retired_tools: list[str] = field(default_factory=list)
    """Names of functions deliberately removed from an earlier deployment.

    To resume a stored session after removing a function, leave it out of
    `tools` and list its old name here. For example, use
    `Agent(model=model, tools=[lookup], retired_tools=["old_lookup"])`.
    The SDK still requires handlers for every current function, and it
    retains earlier tool results in conversation history. This setting
    cannot retire tools with saved policies or approval requirements, or
    change the bindings of an interrupted turn. Supply it on the current
    agent. The SDK does not save this list.
    """

    max_function_tool_concurrency: int | Literal["auto"] | None = "auto"
    """Limit simultaneous Python tool calls in each agent thread.

    For example, `max_function_tool_concurrency=2` lets two of five lookups
    in a Code Mode script run at once. Set `1` to run one at a time or
    `None` to remove the SDK limit. The default keeps live threads serial
    and lets experimental model steps run a batch concurrently.

    A slot covers input checks, approval, execution and output checks.
    Each subagent has its own slots. This setting does not change how many
    tools the model can request.
    """

    reasoning: Reasoning | None = None
    """Overrides for the model's reasoning settings."""

    auto_compact_token_limit: int | None = None
    """Compact history earlier when the active context reaches this many tokens.

    Set a positive integer or leave it at `None` to use the model's limit.
    A larger value cannot raise the model's limit. The count measures the
    current context, so it can decrease after compaction. Experimental
    model steps and provider-managed history do not support this override.
    """

    hooks: list[Hook] = field(default_factory=list)
    """Native command hooks or private `Hook.mcp_tool()` checks for local calls."""

    skills: Sequence[Skill | Path | str] | None = None
    """Use only the supplied skills, SKILL.md files or directories. An empty list turns
    discovery off. With `None`, discover skills for the current environment.
    See `openai_agents.codex.skills` for examples and file access rules.
    """

    # Keep the existing key in saved sessions.
    include_skill_catalog: bool | None = field(
        default=None,
        metadata={
            "validation_alias": AliasChoices("include_skill_catalog", "include_skill_instructions"),
            "serialization_alias": "include_skill_instructions",
        },
    )
    """Set False to hide the skill list from the model. Explicit `$name` requests still work."""

    bundled_skills: bool | None = None
    """Set False to skip bundled skills during discovery. Personal and project skills remain."""

    disabled_skills: Sequence[str | Path] = field(default_factory=list)
    """Exclude these names or SKILL.md paths, even from explicit requests."""

    approval_policy: ApprovalPolicy | None = None
    """When Codex asks for review. Defaults to on-request with a reviewer, never otherwise."""

    guardian: bool = False
    """Use Codex Guardian for eligible native actions and calls from ``mcp_tools``.

    Each MCP call gets a fresh private review unless the app explicitly skips
    that tool. Guardian cannot override an application denial.
    """

    approval_handler: ApprovalHandler | None = None
    """Decide application approval requests. Return True to approve, False to reject."""

    subagents: bool | None = None
    """Set True to enable Codex collaboration, False to disable it, or use the model default."""

    subagent_roles: dict[str, SubagentRole] = field(default_factory=dict)
    """Register trusted native specialists selected by `agent_type` when spawning.

    Set `subagents=True` to enable collaboration. Reopen saved sessions with
    current role definitions. Stored settings cannot authorize a role.
    """

    tool_mode: Literal["direct"] | None = None
    """Set `"direct"` to let the model call tools without Code Mode.

    `None` uses the model's default. To expose only your functions, also
    disable subagents and run without an executor.

    ```python
    from openai_agents.codex import Agent, function_tool

    @function_tool
    def get_forecast(city: str) -> str:
        return f"Light rain in {city}"

    agent = Agent(
        model="gpt-6.2-sol", tools=[get_forecast], tool_mode="direct", subagents=False
    )
    result = await agent.run("Is it raining in Seattle?")
    ```

    Deferred functions use tool search on supported models. A workspace still
    provides shell and file tools. Approval rules still apply.
    """

    code_mode_max_output_tokens: int | None = None
    """Default token budget for each Code Mode exec or wait observation.

    `None` keeps the runtime's 10,000-token default. An explicit exec pragma
    or wait `max_tokens` overrides this setting. Values range from zero to
    `2**53 - 1`. Host byte and media limits still apply. Tool results retained
    for the model also use the separate `tool_output_token_limit`. To retain
    larger cell output, raise both limits. Neither sets the model's answer limit.
    """

    tool_output_token_limit: int | None = None
    """Estimated token budget for tool results retained in model history.

    `None` keeps the model's default or the loaded configuration. An explicit
    non-negative integer overrides that default for all tool results. Core
    adds a serialization allowance. Code Mode observations also have their
    own `code_mode_max_output_tokens` budget and per-call exec/wait limits.
    Raising this limit alone does not increase those observation limits.
    """

    instructions_mode: Literal["custom", "codex"] = "custom"
    """Set `"codex"` to append `instructions` to the default prompt with its generic agent identity.

    Codex supplies separate permission and skill messages in either mode.
    """

    output_type: OutputType | None = None
    """Set a default answer type or supply a JSON Schema with an object root.

    For example, with `output_type=Forecast` where `Forecast` is a Pydantic
    model, `result.final_output` is a `Forecast`. A schema dictionary returns
    a decoded object. `result.output_text` keeps the original text.

    The SDK sends a strict schema and checks the answer before saving it.
    Structured answers use the schema and size limits of `json_schema_check`.
    Reopen stored sessions with the agent to bind its default again.
    For a structured specialist, use `as_tool()`. Handoffs cannot preserve
    the schema and fail before the first request.
    """

    provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None = field(
        default=None, repr=False
    )
    """Override the session default provider for this agent.

    Use `ResponsesProvider` or `ChatCompletionsProvider` for an endpoint.
    Use `CallbackProvider` to supply an async stream of Responses events.

    `None` inherits the provider supplied to `run()`, `stream()` or `session()`. Handoffs
    choose the target agent's override or that same session default. Native
    children inherit the active agent's provider. Model IDs do not select one.
    Providers and credentials are not saved. Bind them again when resuming.
    A provider-bound session with handoffs also requires an explicit session
    default through `provider=` on resume, even when this agent has an override.
    """

    prompt_cache_key: str | None = None
    """Reuse an application-owned cache key across sessions and handoffs.

    None preserves the session-derived key. Scope shared keys to the customer
    or workspace whose cache accounting should be shared. This does not change
    session identity or guarantee a cache hit. Saved sessions retain this value.
    Set the same key on each agent participating in a handoff.
    """

    prompt_cache_ttl: Literal["30m", "12h"] | None = None
    """Minimum lifetime for new prompt cache entries on supported Responses models.

    None preserves the provider default. Longer lifetimes can have higher cache
    write prices. This is separate from older models' prompt_cache_retention.
    """

    def __post_init__(self) -> None:
        from openai_agents.codex.provider import _provider

        _provider(self.provider)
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
        max_turns: int | None = _DEFAULT_MAX_TURNS,
    ) -> FunctionTool:
        """Expose this agent as a returning tool with one string `input` argument.

        Each invocation uses a fresh conversation and closes its session before returning.

        The child uses its provider override or the calling agent's provider.
        It inherits the calling session's personal home and uses the environment supplied here.

        Manager history, executors, and approvals are not inherited or granted by model arguments.

        Return final text by default; a missing final message raises EngineError.

        A trusted output extractor can inspect the completed result and validate its returned text.

        `max_turns` limits each child invocation independently of the caller's budget.

        Errors and cancellation follow the function-tool and agent run lifecycle.

        The application owns durable nested resume, execution limits, and completion verification.

        `workspace=path` and `sandbox=box` are deprecated. Use
        `environment=LocalEnvironment(workspace_directory=path)` or `environment=box`.
        """

        _validate_max_turns(max_turns)

        def bind(
            provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None,
            codex_home: str | None = None,
        ) -> FunctionTool:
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
                    codex_home=codex_home,
                    max_turns=max_turns,
                )
                if custom_output_extractor is not None:
                    output = custom_output_extractor(result)
                    if inspect.isawaitable(output):
                        return await output
                    return output
                if result.output_text is None:
                    if _model_steps.get() is not None:
                        raise RunError(
                            "Agent tool completed without a final message", code="missing_output"
                        )
                    raise EngineError("Agent tool completed without a final message")
                return result.output_text

            return run_agent

        tool = bind(None)
        # Only a plain text child can use the caller's model-step dispatcher.
        supports_steps = (
            (environment is ... or environment is None)
            and workspace is None
            and sandbox is None
            and custom_output_extractor is None
        )
        tool.handler = _AgentToolHandler(
            tool._handler_for_call(None), bind, self if supports_steps else None
        )
        return tool

    def _function_limit(self, default: int | None) -> int | None:
        limit = self.max_function_tool_concurrency
        if limit == "auto":
            return default
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError(
                "max_function_tool_concurrency must be 'auto', None or a positive integer"
            )
        return limit

    def session(
        self,
        *,
        environment: Environment | EllipsisType = ...,
        workspace: str | PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        state: ConversationState | None = None,
        storage: SessionStorage | None = None,
        session_id: str | None = None,
        hooks: RunHooks | None = None,
        context: Any = None,
        provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None = None,
        codex_home: str | PathLike[str] | None = None,
        model_input_filter: model_input.ModelInputFilter | None = None,
        input_guardrail: UserInputGuardrail | None = None,
        output_guardrail: FinalOutputGuardrail | None = None,
    ) -> Session:
        """Open a conversation for multiple turns with `async with`.

        Set `codex_home` to an existing, trusted directory for personal settings
        and local skill discovery. Personal instructions and configuration still
        require their load options. Runtime files stay in a private directory.
        Supply the home again on resume. History can include guidance and skill paths.

        Pass a `RunHooks` subclass instance and optional `context` to observe
        each turn in Python. Its model hooks share the input filter's request
        limit and network requirements. Supply hooks again on resume.

        `workspace=path` and `sandbox=box` are deprecated. Use
        `environment=LocalEnvironment(workspace_directory=path)` or `environment=box`.

        Pass `input_guardrail` to check the original prompt once per turn.
        Return True to accept it. Rejection raises `RunError` before any model
        or tool call and leaves the session usable. Supply the check again on
        resume. See `openai_agents.codex.input_guardrail` for an example.

        Pass `output_guardrail` to check the final answer before saving it.
        Return True to accept it. The check can be async. On rejection, the
        session closes and `RunError.state` keeps completed tool calls and results.
        Supply a check again on resume. See `openai_agents.codex.output_guardrail`.

        Use `model_input_filter` to replace the main agent's model input
        for each request. It receives and returns `ModelInput` and may
        be async. Its edits stay out of conversation history. Supply the
        filter again when reopening. Filtered requests have a 16 MiB limit,
        including history and images. See `openai_agents.codex.model_input`
        for an example and the loopback HTTP requirements.
        """
        return Session(
            self,
            environment=environment,
            workspace=workspace,
            sandbox=sandbox,
            state=state,
            storage=storage,
            session_id=session_id,
            hooks=hooks,
            context=context,
            provider=provider,
            codex_home=codex_home,
            model_input_filter=model_input_filter,
            input_guardrail=input_guardrail,
            output_guardrail=output_guardrail,
        )

    async def resume_approval(
        self,
        session_id: str,
        *,
        storage: SessionStorage,
        turn_id: str,
        call_id: str,
        provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None = None,
        codex_home: str | PathLike[str] | None = None,
    ) -> bool:
        """Ask the current app to decide one saved approval.

        The parent makes no model request. An approved agent tool runs its child.
        Supply the current `provider` and `codex_home` again for that tool if
        the session used them.

        The tool must still declare needs_approval=True and the same non-secret
        approval_revision, schema and policies. The app must bump its revision
        when implementation, destination/account or policy semantics change.
        The saved transformed arguments pass through fresh approval and current
        guardrails; the input transform does not run again. Return False when
        approval or an input guardrail blocks dispatch, True after a checked
        result is saved. Failures raise. Continue with run() or stream() and a
        new prompt. A crash after dispatch requires tool-outcome reconciliation.
        To refuse a pending call even after a tool changes or is removed, use
        ``await storage.deny_approval(session_id, turn_id, call_id)``.
        Protect the SQLite file from edits. Revision checks do not authenticate
        stored records.
        """
        from openai_agents.codex._pending_approval import resume

        return await resume(self, session_id, storage, turn_id, call_id, provider, codex_home)

    async def run(
        self,
        input: str | WavInput | None = None,
        *,
        max_turns: int | None = _DEFAULT_MAX_TURNS,
        text: str | None = None,
        environment: Environment | EllipsisType = ...,
        workspace: str | PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        state: ConversationState | None = None,
        storage: SessionStorage | None = None,
        session_id: str | None = None,
        hooks: RunHooks | None = None,
        context: Any = None,
        store: ConversationStore | None = None,
        conversation_id: str | None = None,
        provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None = None,
        codex_home: str | PathLike[str] | None = None,
        model_input_filter: model_input.ModelInputFilter | None = None,
        input_guardrail: UserInputGuardrail | None = None,
        output_guardrail: FinalOutputGuardrail | None = None,
        output_type: OutputType | None = None,
        previous_response_id: str | None = None,
        server_conversation_id: str | None = None,
        store_response: bool = False,
        stored_input_filter: model_input.ModelInputFilter | None = None,
    ) -> RunResult:
        """Run one turn in a fresh session, optionally resuming from a snapshot or stored ID.

        Pass a `RunHooks` instance and optional `context` to observe agent
        activation, handoffs, model requests and responses, local tool calls
        and the final answer. Set command hooks on the agent.

        By default, `max_turns=None` lets the main agent make as many model calls
        as it needs. Pass `max_turns=10` to stop before the 11th call. Handoffs
        share the limit. Each call counts once regardless of how many tools it
        requests. If another call would exceed the limit, the SDK raises
        `MaxTurnsExceeded`. Completed tool effects remain. The limit applies
        only to this run and excludes native child agents.

        Use `store_response=True` to start a new chain of stored Responses.
        Pass `previous_response_id` or `server_conversation_id` to continue
        existing server history. Each option enables server storage for this turn
        and uses standard Responses. The deprecated `conversation_id` is a key
        for the local `store` only.
        Continue with the same conversation ID or the final response ID from
        `result.usage.responses[-1].response_id`. The local state contains only
        this turn. You can use function tools in Code Mode or direct mode.
        Omit executors, subagents, handoffs, Guardian, output checks, local
        storage and temporary `model_input_filter` edits.

        To add trusted context, pass `stored_input_filter`. It sees only the
        new input for each request. It can add system or developer text
        messages and set instructions or cache options. The provider can
        store these edits. Preserve existing items, including tool results.
        Pass the filter again on each new turn.
        The provider owns the history. Local automatic compaction is disabled,
        so leave `auto_compact_token_limit` unset. With `load_config=True`,
        set `subagents=False` explicitly.
        The same 16 MiB and loopback limits as model hooks apply. If the
        connection drops, check remote history before retrying.

        The following arguments are deprecated.

        - `text=` → pass the prompt positionally or use `input=`.
        - `workspace=path` → use `environment=LocalEnvironment(workspace_directory=path)`.
        - `sandbox=box` → use `environment=box`.
        - `store=` and `conversation_id=` → start a session with `storage=`. To resume,
          pass `storage=`, the stored Codex `session_id=` and the current `environment=`.

        Pass `output_type` to override the agent default for this turn only.
        Use `str` for plain text. An invalid answer raises `RunError` with code
        `output_rejected`. Completed tools remain in the returned error state.
        See `Agent.session` for guardrails and `model_input_filter`.
        """
        prompt = _turn_input(input, text)
        run_steps = _model_steps.get()
        if run_steps is not None:
            if isinstance(prompt, WavInput):
                raise RunError("Model steps cannot accept WAV input", code="unsupported_step")
            if output_type is not None or self.output_type is not None:
                raise RunError("Model steps cannot set an output type", code="unsupported_step")
            if input_guardrail is not None:
                raise RunError("Model steps cannot check user input", code="unsupported_step")
            if output_guardrail is not None:
                raise RunError("Model steps cannot check final output", code="unsupported_step")
            if self.handoffs or hooks is not None or context is not None:
                raise RunError(
                    "Model steps cannot run Python lifecycle hooks or handoffs",
                    code="unsupported_step",
                )
            options = (
                model_input_filter,
                stored_input_filter,
                workspace,
                sandbox,
                state,
                storage,
                session_id,
                store,
                conversation_id,
                previous_response_id,
                server_conversation_id,
                provider,
                codex_home,
            )
            if (
                store_response
                or (environment is not ... and environment is not None)
                or any(value is not None for value in options)
            ):
                raise RunError(
                    "Model steps require a fresh conversation without storage or an executor",
                    code="unsupported_step",
                )
            _validate_max_turns(max_turns)
            return await run_steps(self, prompt, max_turns)
        return await _drain(
            self.stream(
                prompt,
                max_turns=max_turns,
                environment=environment,
                workspace=workspace,
                sandbox=sandbox,
                state=state,
                storage=storage,
                session_id=session_id,
                hooks=hooks,
                context=context,
                provider=provider,
                codex_home=codex_home,
                model_input_filter=model_input_filter,
                input_guardrail=input_guardrail,
                output_guardrail=output_guardrail,
                output_type=output_type,
                store=store,
                conversation_id=conversation_id,
                previous_response_id=previous_response_id,
                server_conversation_id=server_conversation_id,
                store_response=store_response,
                stored_input_filter=stored_input_filter,
            )
        )

    @_turn_stream
    async def stream(
        self,
        input: str | WavInput | None = None,
        *,
        max_turns: int | None = _DEFAULT_MAX_TURNS,
        text: str | None = None,
        environment: Environment | EllipsisType = ...,
        workspace: str | PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        state: ConversationState | None = None,
        storage: SessionStorage | None = None,
        session_id: str | None = None,
        hooks: RunHooks | None = None,
        context: Any = None,
        store: ConversationStore | None = None,
        conversation_id: str | None = None,
        provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None = None,
        codex_home: str | PathLike[str] | None = None,
        model_input_filter: model_input.ModelInputFilter | None = None,
        input_guardrail: UserInputGuardrail | None = None,
        output_guardrail: FinalOutputGuardrail | None = None,
        output_type: OutputType | None = None,
        previous_response_id: str | None = None,
        server_conversation_id: str | None = None,
        store_response: bool = False,
        stored_input_filter: model_input.ModelInputFilter | None = None,
    ) -> AsyncGenerator[RunEvent, None]:
        """Yield live events, then the result after shutdown and any store commit.

        With an output guardrail or a structured answer, read the accepted
        answer from the final result. `output_type` works as in `run()`.
        The stream omits assistant message events and text deltas.
        `max_turns`, `hooks`, `context`, `previous_response_id` and
        `server_conversation_id` work as in `run()`. Use `store_response=True` to start
        a new chain of stored Responses. As in `run()`, the provider can store
        the context you add with `stored_input_filter`.

        The following arguments are deprecated.

        - `text=` → pass the prompt positionally or use `input=`.
        - `workspace=path` → use `environment=LocalEnvironment(workspace_directory=path)`.
        - `sandbox=box` → use `environment=box`.
        - `store=` and `conversation_id=` → start a session with `storage=`. To resume,
          pass `storage=`, the stored Codex `session_id=` and the current `environment=`.

        See `Agent.session` for `input_guardrail`, `output_guardrail` and `model_input_filter`.
        """
        prompt = _turn_input(input, text)
        _validate_max_turns(max_turns)
        if store is not None and storage is not None:
            raise ValueError("Pass either store or storage")
        history = None
        if not isinstance(store_response, bool):
            raise TypeError("store_response must be a bool")
        if store_response or previous_response_id is not None or server_conversation_id is not None:
            from openai_agents.codex._remote_history import RemoteHistory

            history = RemoteHistory(previous_response_id, server_conversation_id)
            if any(
                value is not None for value in (state, storage, session_id, store, conversation_id)
            ):
                raise ValueError("OpenAI history cannot be combined with local history")
            if (
                model_input_filter is not None
                or output_guardrail is not None
                or (output_type if output_type is not None else self.output_type) not in (None, str)
            ):
                raise ValueError("OpenAI history cannot store temporary edits or unchecked answers")
            if self.auto_compact_token_limit is not None:
                raise ValueError("OpenAI history does not support auto_compact_token_limit")
            if self.load_config and self.subagents is None:
                raise ValueError("OpenAI history with load_config=True requires subagents=False")
            if (
                self.handoffs
                or self.guardian
                or self.subagents
                or workspace is not None
                or sandbox is not None
                or (environment is not ... and environment is not None)
                or any(not isinstance(tool, FunctionTool) for tool in self.tools)
            ):
                raise ValueError(
                    "OpenAI history requires function tools without an executor, "
                    "subagents, handoffs or Guardian"
                )
            model_input_filter = stored_input_filter
        elif stored_input_filter is not None:
            raise ValueError("stored_input_filter requires OpenAI history")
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
                    hooks=hooks,
                    context=context,
                    provider=provider,
                    codex_home=codex_home,
                    model_input_filter=model_input_filter,
                    input_guardrail=input_guardrail,
                    output_guardrail=output_guardrail,
                )._with_remote_history(history) as session,
                aclosing(
                    session.stream(prompt, max_turns=max_turns, output_type=output_type)
                ) as events,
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


_model_steps: ContextVar[Callable[[Agent, str, int | None], Awaitable[RunResult]] | None] = (
    ContextVar("codex_model_steps", default=None)
)


@_deprecated("Use await agent.run(prompt).", category=None)
class Runner:
    """Deprecated. Use `await agent.run(prompt)` for a Codex turn."""

    @staticmethod
    async def run(
        agent: Agent,
        input: str | WavInput | None = None,
        *,
        max_turns: int | None = _DEFAULT_MAX_TURNS,
        text: str | None = None,
        environment: Environment | EllipsisType = ...,
        workspace: str | PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        state: ConversationState | None = None,
        storage: SessionStorage | None = None,
        session_id: str | None = None,
        store: ConversationStore | None = None,
        conversation_id: str | None = None,
        provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None = None,
        codex_home: str | PathLike[str] | None = None,
    ) -> RunResult:
        """Deprecated. Use `await agent.run(prompt)` and see `Agent.run` for keyword migrations."""
        if not isinstance(agent, Agent):
            raise TypeError("Use openai_agents.classic.Runner for Classic agents")
        return await agent.run(
            input,
            max_turns=max_turns,
            text=text,
            environment=environment,
            workspace=workspace,
            sandbox=sandbox,
            state=state,
            storage=storage,
            session_id=session_id,
            provider=provider,
            codex_home=codex_home,
            store=store,
            conversation_id=conversation_id,
        )
