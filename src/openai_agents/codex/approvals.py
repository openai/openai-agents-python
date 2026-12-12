import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, TypeAlias

from openai_agents.codex._threads import run_sync
from openai_agents.codex.errors import RunError

ApprovalPolicy: TypeAlias = Literal["never", "on-request", "untrusted"]


@dataclass(frozen=True, kw_only=True)
class ApprovalRequest:
    """One proposed action for the application to approve or deny.

    For a command launch, check both ``details["sandbox_permissions"]`` and
    ``details["effective_sandbox"]``. The former describes the permissions
    Codex requests for this attempt, including any grants from the turn.
    The latter describes the execution policy if you approve it.

    - ``workspace-write`` allows writes in the workspace and permitted temporary paths.
    - ``workspace-write-with-additional-permissions`` also applies ``additional_permissions``.
    - ``none`` and ``escalated-with-restrictions`` allow writes outside the workspace.
      The latter keeps the policy's read restrictions.
    - ``external`` leaves isolation to the executor.

    Review each attempt separately. A retry can reuse the same ``call_id`` with
    a new ``approval_id`` and broader permissions. The optional ``reason`` contains
    the command's justification. Deny any scope you cannot verify.
    """

    kind: Literal["command", "patch", "permissions", "function_tool"]
    thread_id: str
    turn_id: str
    call_id: str
    details: dict[str, Any]


ApprovalHandler: TypeAlias = Callable[[ApprovalRequest], bool | Awaitable[bool]]


async def _approve(handler: ApprovalHandler | None, request: ApprovalRequest) -> bool:
    if handler is None:
        return False
    try:
        decision: bool | Awaitable[bool]
        if inspect.iscoroutinefunction(handler):
            decision = handler(request)
        else:
            decision = await run_sync(lambda: handler(request))
        if inspect.isawaitable(decision):
            decision = await decision
        if not isinstance(decision, bool):
            raise TypeError("Approval handler must return True or False")
        return decision
    except Exception as error:
        raise RunError(
            f"Approval handler failed for {request.kind} {request.call_id!r}: {error}",
            code="approval_error",
        ) from error
