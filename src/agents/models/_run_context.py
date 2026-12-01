from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .._redaction import current_redactor, redaction_scope

if TYPE_CHECKING:
    from ..agent import Agent
    from ..lifecycle import RunHooks
    from ..run_config import RunConfig, ToolExecutionConfig
    from ..run_context import RunContextWrapper
    from ..run_internal.resumable_session import ResumableRun


@dataclass(frozen=True)
class ModelToolHooks:
    run_config: RunConfig | None = field(default=None, kw_only=True, repr=False)
    agent: Agent[Any]
    context: RunContextWrapper[Any]
    lifecycle: RunHooks[Any]
    settings: ToolExecutionConfig | None
    resumable: bool = False


_MODEL_RUN_CONTEXT: ContextVar[tuple[object | None, ModelToolHooks | None, ResumableRun | None]] = (
    ContextVar("model_run_context", default=(None, None, None))
)


@contextmanager
def model_run_context(owner: object, hooks: ModelToolHooks | None = None) -> Iterator[None]:
    token = _MODEL_RUN_CONTEXT.set((owner, hooks, None))
    try:
        # Retry decisions need the original provider error. Once they finish,
        # discard any reflected request, response body and exception chain.
        with redaction_scope(current_redactor()):
            yield
    finally:
        _MODEL_RUN_CONTEXT.reset(token)


def get_model_run_owner() -> object | None:
    return _MODEL_RUN_CONTEXT.get()[0]


def get_model_tool_hooks() -> ModelToolHooks | None:
    return _MODEL_RUN_CONTEXT.get()[1]


@contextmanager
def _bind_session(session: ResumableRun | None) -> Iterator[None]:
    owner, hooks, _ = _MODEL_RUN_CONTEXT.get()
    token = _MODEL_RUN_CONTEXT.set((owner, hooks, session))
    try:
        yield
    finally:
        _MODEL_RUN_CONTEXT.reset(token)


def _model_session() -> ResumableRun | None:
    return _MODEL_RUN_CONTEXT.get()[2]
