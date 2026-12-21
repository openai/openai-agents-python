from __future__ import annotations

import asyncio
import copy
from typing import Any

from ..logger import log_model_action_warning, logger
from ..models.interface import ModelProvider
from ..run_config import RunConfig, _coerce_run_config
from .plugins import PluginRun


def _normalize_run_config_for_runner(
    value: RunConfig | dict[str, Any] | None,
) -> tuple[RunConfig, bool]:
    """Normalize a run config and report whether Runner created its model provider."""
    owns_model_provider = value is None or (
        isinstance(value, dict) and "model_provider" not in value
    )
    run_config = RunConfig() if value is None else _coerce_run_config(value)
    if run_config.plugins or run_config._plugin_run is not None:
        # An app can copy ToolContext.run_config and remove every plugin for a child run.
        run_config = copy.copy(run_config)
        run_config.plugins = tuple(run_config.plugins)
        run_config._plugin_run = PluginRun(run_config.plugins) if run_config.plugins else None
        if run_config._plugin_run is not None and run_config._plugin_run.assistant_filters:
            # Model adapters trace the unfiltered response before it reaches the runner.
            run_config.trace_include_sensitive_data = False
    return run_config, owns_model_provider


async def _close_runner_owned_model_provider(model_provider: ModelProvider) -> None:
    """Finish provider cleanup despite repeated cancellation, then restore cancellation."""

    async def close() -> None:
        try:
            await model_provider.aclose()
        except Exception as error:
            log_model_action_warning(
                logger,
                "Failed to close model provider created for run",
                error,
            )

    close_task = asyncio.create_task(close())
    try:
        await asyncio.shield(close_task)
    except asyncio.CancelledError:
        while not close_task.done():
            try:
                await asyncio.shield(close_task)
            except asyncio.CancelledError:
                continue
        if not close_task.cancelled():
            close_task.result()
        raise
