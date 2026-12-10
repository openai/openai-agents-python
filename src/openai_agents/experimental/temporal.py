"""Temporary adapter for Temporal's OpenAI Agents plugin in a v1-only process.

Import this module before importing workflows or Temporal's Agents plugin.
It aliases the loaded Classic modules as `agents` for the life of the process.
Use the original Temporal `activity_as_tool` and register each tool as usual.
See `examples/codex/temporal.md` for installation and replay constraints.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from dataclasses import replace
from importlib.metadata import PackageNotFoundError, version
from importlib.util import find_spec
from typing import Any

from openai_agents import classic
from openai_agents.codex import RunError
from openai_agents.experimental._temporal_subagents import run_with_subagents
from openai_agents.experimental.model_steps import run_model_step, use_model_steps

__all__ = ["OpenAIAgentsPlugin", "TemporalToolCatalog", "run_with_subagents"]

_INSTALL = "Install temporalio[openai-agents,opentelemetry]==1.28.0 with the pinned v1 SDK."

try:
    if version("temporalio") != "1.28.0":
        raise ImportError(_INSTALL)
    version("opentelemetry-sdk")

    from temporalio import activity, workflow
    from temporalio.common import RetryPolicy
    from temporalio.exceptions import ApplicationError
    from temporalio.plugin import SimplePlugin
    from temporalio.worker import (
        ExecuteWorkflowInput,
        HandleSignalInput,
        HandleUpdateInput,
        Interceptor,
        ReplayerConfig,
        WorkerConfig,
        WorkflowInboundInterceptor,
        WorkflowInterceptorClassInput,
        WorkflowRunner,
    )
    from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner

    from openai_agents.experimental._temporal_catalog import TemporalToolCatalog
except PackageNotFoundError as exc:
    raise ImportError(_INSTALL) from exc

if (
    any(name == "agents" or name.startswith("agents.") for name in sys.modules)
    or find_spec("agents") is not None
):
    raise ImportError("Use a fresh v1 environment without a separate 'agents' package.")

# Temporal 1.28 imports Classic's runner, tracing and tool submodules directly.
# Aliasing only the package would give these modules separate classes and globals.
_aliases = {
    "agents" + name.removeprefix(classic.__name__): module
    for name, module in sys.modules.copy().items()
    if name == classic.__name__ or name.startswith(classic.__name__ + ".")
}
sys.modules.update(_aliases)
try:
    from temporalio.contrib.openai_agents import (
        ModelActivityParameters,
        OpenAIAgentsPlugin as _TemporalPlugin,
        SandboxClientProvider,
        StatefulMCPServerProvider,
        StatelessMCPServerProvider,
    )
except Exception:
    for _name in _aliases:
        del sys.modules[_name]
    raise
del _aliases


@activity.defn(name="codex_model")
async def _model_step(request: dict[str, Any]) -> dict[str, Any]:
    try:
        return await run_model_step(request)
    except RunError as exc:
        if exc.code != "unsupported_step" and exc.retryable is not False:
            raise
        raise ApplicationError(str(exc), type=exc.code, non_retryable=True) from exc
    except ValueError as exc:
        raise ApplicationError("Invalid Codex model step", non_retryable=True) from exc


class _CodexInterceptor(Interceptor):
    def __init__(self, params: ModelActivityParameters) -> None:
        self.params = params

    def workflow_interceptor_class(
        self, _input: WorkflowInterceptorClassInput
    ) -> type[WorkflowInboundInterceptor]:
        params = self.params

        async def schedule(request: dict[str, Any]) -> dict[str, Any]:
            summary = params.summary_override
            if (
                params.use_local_activity
                or params.heartbeat_timeout is not None
                or (summary is not None and not isinstance(summary, str))
            ):
                raise ApplicationError(
                    "Use remote Codex model activities without heartbeats or dynamic summaries",
                    non_retryable=True,
                )
            return await workflow.execute_activity(
                _model_step,
                request,
                task_queue=params.task_queue,
                start_to_close_timeout=params.start_to_close_timeout,
                schedule_to_start_timeout=params.schedule_to_start_timeout,
                schedule_to_close_timeout=params.schedule_to_close_timeout,
                retry_policy=params.retry_policy or RetryPolicy(maximum_attempts=1),
                cancellation_type=params.cancellation_type,
                versioning_intent=params.versioning_intent,
                priority=params.priority,
                summary=summary,
            )

        class InWorkflow(WorkflowInboundInterceptor):
            async def execute_workflow(self, input: ExecuteWorkflowInput) -> Any:
                with use_model_steps(schedule):
                    return await self.next.execute_workflow(input)

            async def handle_signal(self, input: HandleSignalInput) -> None:
                with use_model_steps(schedule):
                    await self.next.handle_signal(input)

            async def handle_update_handler(self, input: HandleUpdateInput) -> Any:
                with use_model_steps(schedule):
                    return await self.next.handle_update_handler(input)

        return InWorkflow


def _share_sdk(runner: WorkflowRunner | None) -> WorkflowRunner:
    if isinstance(runner, SandboxedWorkflowRunner):
        # The workflow and interceptor must share the same task-local dispatcher.
        return replace(
            runner, restrictions=runner.restrictions.with_passthrough_modules("openai_agents")
        )
    assert runner is not None
    return runner


class OpenAIAgentsPlugin(_TemporalPlugin):
    """Add per-generation Codex activities to Temporal 1.28's Classic plugin.

    The worker also registers `codex_model` unless `register_activities=False`.
    Codex uses native inference and defaults to one activity attempt. An
    explicit model retry policy applies to both runtimes. `model_provider`
    configures Classic only. Use this plugin on the replayer as well.
    """

    def __init__(
        self,
        model_params: ModelActivityParameters | None = None,
        model_provider: classic.ModelProvider | None = None,
        mcp_server_providers: Sequence[StatelessMCPServerProvider | StatefulMCPServerProvider] = (),
        sandbox_clients: Sequence[SandboxClientProvider] = (),
        register_activities: bool = True,
        add_temporal_spans: bool = True,
        use_otel_instrumentation: bool = False,
    ) -> None:
        params = model_params if model_params is not None else ModelActivityParameters()
        super().__init__(
            model_params=params,
            model_provider=model_provider,
            mcp_server_providers=mcp_server_providers,
            sandbox_clients=sandbox_clients,
            register_activities=register_activities,
            add_temporal_spans=add_temporal_spans,
            use_otel_instrumentation=use_otel_instrumentation,
        )
        self._codex = SimplePlugin(
            name="Codex",
            activities=[_model_step] if register_activities else [],
            interceptors=[_CodexInterceptor(params)],
            workflow_runner=_share_sdk,
            workflow_failure_exception_types=[RunError],
        )

    def configure_worker(self, config: WorkerConfig) -> WorkerConfig:
        return self._codex.configure_worker(super().configure_worker(config))

    def configure_replayer(self, config: ReplayerConfig) -> ReplayerConfig:
        return self._codex.configure_replayer(super().configure_replayer(config))
