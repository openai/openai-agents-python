from __future__ import annotations

import logging
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generic, cast

from ..agent import Agent
from ..exceptions import UserError, _SandboxSnapshotConflictError
from ..items import TResponseInputItem
from ..logger import log_model_and_tool_action_warning
from ..model_settings import ModelSettings
from ..result import RunResult, RunResultStreaming
from ..run_config import RunConfig
from ..run_context import RunContextWrapper, TContext
from ..run_internal.agent_bindings import (
    AgentBindings,
    bind_execution_agent,
    bind_public_agent,
)
from ..run_internal.run_cancellation import (
    _in_run_scope,
    _owner_cancelled,
    _raise_if_stopped,
    _run_cleanup,
)
from ..run_state import RunState
from ..tracing import custom_span, get_current_trace
from ..tracing.context import TraceCtxManager
from .capabilities import Capability
from .capabilities.memory import Memory
from .memory.manager import SandboxMemoryGenerationManager, get_or_create_memory_generation_manager
from .memory.rollouts import (
    RolloutTerminalMetadata,
    build_rollout_payload,
    build_rollout_payload_from_result,
)
from .runtime_agent_preparation import (
    clone_capabilities,
    prepare_sandbox_agent,
    prepare_sandbox_input,
)
from .runtime_session_manager import SandboxRuntimeSessionManager
from .sandbox_agent import SandboxAgent
from .session.base_sandbox_session import BaseSandboxSession
from .types import User
from .workspace_paths import SandboxWorkspaceScope, sandbox_path_str

logger = logging.getLogger(__name__)


@dataclass
class _SandboxPreparedAgent(Generic[TContext]):
    bindings: AgentBindings[TContext]
    input: str | list[TResponseInputItem]


@dataclass
class _SandboxPreparedAgentCache(Generic[TContext]):
    agent: Agent[TContext]
    session: BaseSandboxSession
    run_as_name: str | None


def _supports_trace_spans() -> bool:
    current_trace = get_current_trace()
    return current_trace is not None and current_trace.export() is not None


def _stream_memory_input_override(
    result: RunResultStreaming,
) -> list[TResponseInputItem] | None:
    if (
        result._conversation_id is not None
        or result._previous_response_id is not None
        or result._auto_previous_response_id
    ):
        return None
    return result._original_input_for_persistence


class SandboxRuntime(Generic[TContext]):
    def __init__(
        self,
        *,
        starting_agent: Agent[TContext],
        run_config: RunConfig | None,
        rollout_id: str | None = None,
        run_state: RunState[TContext] | None,
    ) -> None:
        self._sandbox_config = run_config.sandbox if run_config is not None else None
        self._tracing_disabled = run_config.tracing_disabled if run_config is not None else False
        self._trace_include_sensitive_data = (
            run_config.trace_include_sensitive_data if run_config is not None else True
        )
        self._run_config_model = run_config.model if run_config is not None else None
        self._workspace_scope = SandboxWorkspaceScope.from_cwd(
            self._sandbox_config.cwd if self._sandbox_config is not None else None
        )
        # The runner resolves this before constructing the runtime. It can be None only when
        # sandbox is disabled or tests instantiate the runtime directly.
        self._rollout_id = rollout_id
        self._run_state = run_state
        self._active_memory_capability: Memory | None = None
        self._session_manager = SandboxRuntimeSessionManager(
            starting_agent=starting_agent,
            sandbox_config=self._sandbox_config,
            run_state=run_state,
        )
        self._prepared_agents: dict[int, _SandboxPreparedAgentCache[TContext]] = {}

    @property
    def enabled(self) -> bool:
        return self._session_manager.enabled

    @property
    def current_session(self) -> BaseSandboxSession | None:
        return self._session_manager.current_session

    def apply_result_metadata(self, result: RunResult | RunResultStreaming) -> None:
        session = self.current_session
        result._sandbox_session = session
        if isinstance(result, RunResultStreaming):

            async def _cleanup_and_store() -> None:
                # Cleanup can run in a callback or consumer task outside the run-loop mask.
                with (
                    TraceCtxManager(
                        workflow_name="Sandbox cleanup",
                        trace_id=None,
                        group_id=None,
                        metadata=None,
                        tracing=None,
                        disabled=True,
                    )
                    if self.enabled and self._tracing_disabled
                    else nullcontext()
                ):

                    async def save_memory() -> None:
                        if _owner_cancelled():
                            return
                        try:
                            await self.enqueue_memory_result(
                                result,
                                input_override=_stream_memory_input_override(result),
                            )
                        except Exception as error:
                            log_model_and_tool_action_warning(
                                logger,
                                "Failed to enqueue sandbox memory after streamed run",
                                error,
                            )

                    async def release() -> None:
                        await self.cleanup(result, failed=result._sandbox_run_failed())

                    scoped = _in_run_scope()
                    memory_finished = False
                    try:
                        if scoped:
                            await result._await_stream_release(
                                _run_cleanup("persisting", save_memory), saving=True
                            )
                        else:
                            await save_memory()
                        memory_finished = True
                    finally:
                        try:
                            if scoped:
                                await result._await_stream_release(release())
                            else:
                                await release()
                        except _SandboxSnapshotConflictError:
                            # Preserve cancellation from the inline memory writer.
                            if memory_finished:
                                raise
                        finally:
                            result._sandbox_session = None

            result._sandbox_cleanup = _cleanup_and_store

    def assert_agent_supported(self, agent: Agent[TContext]) -> None:
        if isinstance(agent, SandboxAgent) and self._sandbox_config is None:
            raise UserError("SandboxAgent execution requires `RunConfig(sandbox=...)`")

    async def enqueue_memory_result(
        self,
        result: RunResult | RunResultStreaming,
        *,
        exception: BaseException | None = None,
        input_override: str | list[TResponseInputItem] | None = None,
    ) -> None:
        manager = self._memory_generation_manager()
        if manager is None or self._rollout_id is None:
            return
        payload = build_rollout_payload_from_result(
            result,
            exception=exception,
            input_override=input_override,
        )
        await manager.enqueue_rollout_payload(
            payload,
            rollout_id=self._rollout_id,
            tracing_disabled=self._tracing_disabled,
            trace_include_sensitive_data=self._trace_include_sensitive_data,
        )

    async def enqueue_memory_payload(
        self,
        *,
        input: str | list[TResponseInputItem],
        new_items: list[Any],
        final_output: object,
        interruptions: list[Any],
        terminal_metadata: RolloutTerminalMetadata,
    ) -> None:
        manager = self._memory_generation_manager()
        if manager is None or self._rollout_id is None:
            return
        payload = build_rollout_payload(
            input=input,
            new_items=new_items,
            final_output=final_output,
            interruptions=interruptions,
            terminal_metadata=terminal_metadata,
        )
        await manager.enqueue_rollout_payload(
            payload,
            rollout_id=self._rollout_id,
            tracing_disabled=self._tracing_disabled,
            trace_include_sensitive_data=self._trace_include_sensitive_data,
        )

    def _memory_generation_manager(self) -> SandboxMemoryGenerationManager | None:
        session = self.current_session
        if (
            session is None
            or self._active_memory_capability is None
            or self._active_memory_capability.generate is None
        ):
            return None
        return get_or_create_memory_generation_manager(
            session=session,
            memory=self._active_memory_capability,
        )

    async def prepare_agent(
        self,
        *,
        current_agent: Agent[TContext],
        current_input: str | list[TResponseInputItem],
        context_wrapper: RunContextWrapper[TContext],
        is_resumed_state: bool,
    ) -> _SandboxPreparedAgent[TContext]:
        self.assert_agent_supported(current_agent)
        memory = _get_memory_capability(current_agent)
        # In a scoped handoff, change memory settings together with session selection.
        if not _in_run_scope() or not isinstance(current_agent, SandboxAgent):
            self._active_memory_capability = memory
        if not isinstance(current_agent, SandboxAgent):
            return _SandboxPreparedAgent(
                bindings=bind_public_agent(current_agent),
                input=current_input,
            )

        span_cm = (
            custom_span(
                "sandbox.prepare_agent",
                data={"agent_name": current_agent.name},
            )
            if _supports_trace_spans()
            else nullcontext(None)
        )
        with span_cm:
            _raise_if_stopped()
            # Application tools and the capability selection may have changed since construction.
            current_agent._validate_skill_bindings()
            self._session_manager.acquire_agent(current_agent)
            cached_preparation = self._prepared_agents.get(id(current_agent))
            prepared_capabilities = clone_capabilities(current_agent.capabilities)
            self._active_memory_capability = memory
            session = await self._session_manager.ensure_session(
                agent=current_agent,
                capabilities=prepared_capabilities,
                is_resumed_state=is_resumed_state,
            )
            run_as = _coerce_run_as_user(current_agent.run_as)
            await _validate_workspace_scope(
                session=session,
                scope=self._workspace_scope,
                run_as=run_as,
            )
            _raise_if_stopped()
            prepared_agent: Agent[TContext]
            if cached_preparation is not None and cached_preparation.session is session:
                # Reuse the cached execution agent's bound capability instances so context
                # processing can depend on live session state and preserve per-run state.
                cached_agent = cast(SandboxAgent[TContext], cached_preparation.agent)
                prepared_agent = cached_agent
                cached_capabilities = cached_agent.capabilities
                _bind_capability_run_as(cached_capabilities, run_as)
                prepared_input = prepare_sandbox_input(
                    cached_capabilities,
                    current_input,
                )
                run_as_name = run_as.name if run_as is not None else None
                if cached_preparation.run_as_name != run_as_name:
                    prepared_agent = prepare_sandbox_agent(
                        agent=current_agent,
                        session=session,
                        capabilities=cached_capabilities,
                        run_config_model=self._run_config_model,
                        workspace_scope=self._workspace_scope,
                    )
                    self._prepared_agents[id(current_agent)] = _SandboxPreparedAgentCache(
                        agent=prepared_agent,
                        session=session,
                        run_as_name=run_as_name,
                    )
                return _SandboxPreparedAgent(
                    bindings=bind_execution_agent(
                        public_agent=current_agent,
                        execution_agent=prepared_agent,
                        model_settings_overrides=ModelSettings(
                            extra_args=prepared_agent.model_settings.extra_args
                        ),
                    ),
                    input=prepared_input,
                )

            # Bind before context processing: capabilities may inspect self.session while
            # transforming input.
            for capability in prepared_capabilities:
                capability.bind(session)
                capability.bind_workspace_scope(self._workspace_scope)
            _bind_capability_run_as(prepared_capabilities, run_as)
            prepared_input = prepare_sandbox_input(prepared_capabilities, current_input)
            prepared_agent = prepare_sandbox_agent(
                agent=current_agent,
                session=session,
                capabilities=prepared_capabilities,
                run_config_model=self._run_config_model,
                workspace_scope=self._workspace_scope,
            )
            self._prepared_agents[id(current_agent)] = _SandboxPreparedAgentCache(
                agent=prepared_agent,
                session=session,
                run_as_name=run_as.name if run_as is not None else None,
            )
            return _SandboxPreparedAgent(
                bindings=bind_execution_agent(
                    public_agent=current_agent,
                    execution_agent=prepared_agent,
                    model_settings_overrides=ModelSettings(
                        extra_args=prepared_agent.model_settings.extra_args
                    ),
                ),
                input=prepared_input,
            )

    async def cleanup(
        self,
        result: RunResult | RunResultStreaming | None = None,
        *,
        failed: bool = False,
        retained_state: bool = False,
    ) -> dict[str, object] | None:
        should_trace_cleanup = self.current_session is not None or bool(self._prepared_agents)
        span_cm = (
            custom_span("sandbox.cleanup", data={})
            if should_trace_cleanup and _supports_trace_spans()
            else nullcontext(None)
        )
        # A failed Session append can leave only the live continuation. A parent can
        # also retain a child's approval result before the child's cleanup finishes.
        # A graceful stop can also leave a workspace before the first model step exists.
        checkpoint = self._run_state
        stopped_after_turn = isinstance(result, RunResultStreaming) and result._stopped_after_turn
        if checkpoint is not None and checkpoint._current_step is None and not stopped_after_turn:
            checkpoint = None
        with span_cm:
            try:
                recoverable = (
                    checkpoint is not None
                    and not checkpoint._terminal_unrecoverable
                    and not checkpoint._handoff_guardrails_pending
                    and not (
                        isinstance(result, RunResultStreaming)
                        and result._initial_input_guardrails_pending
                    )
                    and (result is not None or retained_state)
                    # Agent tools retain successful child results only for pending approvals.
                    and (failed or (result is not None and bool(result.interruptions)))
                )
                saved = await self._session_manager.cleanup(failed=failed, recoverable=recoverable)
            except BaseException:
                if checkpoint is not None:
                    checkpoint._terminal_unrecoverable = True
                if result is not None and result.interruptions:
                    result._lost_child_result = True
                raise
            finally:
                self._prepared_agents.clear()
        if checkpoint is not None and saved is not None:
            checkpoint._sandbox = saved
        if result is not None:
            result._sandbox_resume_state = saved
        return saved


def _get_memory_capability(agent: Agent[TContext]) -> Memory | None:
    if not isinstance(agent, SandboxAgent):
        return None
    for capability in agent.capabilities:
        if isinstance(capability, Memory):
            return capability
    return None


def _coerce_run_as_user(run_as: User | str | None) -> User | None:
    if run_as is None:
        return None
    if isinstance(run_as, User):
        return run_as
    return User(name=run_as)


def _bind_capability_run_as(capabilities: Sequence[Capability], user: User | None) -> None:
    for capability in capabilities:
        capability.bind_run_as(user)


async def _validate_workspace_scope(
    *,
    session: BaseSandboxSession,
    scope: SandboxWorkspaceScope,
    run_as: User | None,
) -> None:
    cwd = scope.cwd
    if cwd is None:
        return

    resolved_cwd = sandbox_path_str(session.normalize_path(cast(Path | str, scope.anchor("."))))
    for test_flag in ("-d", "-x"):
        _raise_if_stopped()
        result = await session.exec(
            "test",
            test_flag,
            resolved_cwd,
            shell=False,
            user=run_as,
        )
        if not result.ok():
            raise UserError(
                f"Sandbox working directory `{sandbox_path_str(cwd)}` does not exist or is not "
                "accessible for the configured sandbox user"
            )
