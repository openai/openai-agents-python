from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

_Status = Literal["succeeded", "failed", "cancelled", "rejected", "awaiting_approval"]
_RejectionReason = Literal[
    "unknown_tool", "disabled", "input_guardrail", "output_guardrail", "approval"
]


@dataclass(frozen=True, slots=True)
class ToolExecutionRecord:
    """The latest outcome the runner observed for a local function call.

    The call ID identifies a call within one run. An agent tool stays in
    `awaiting_approval` while its child waits. The child's calls belong to
    the child result. A handled exception or timeout counts as a failure.
    Cancellation includes calls the runner abandoned before dispatch.
    An output guardrail can reject a result after the tool ran.

    A record cannot tell you whether a tool changed external data. Check the
    service before retrying. Treat call IDs and tool names as untrusted input.
    """

    call_id: str
    tool_name: str
    status: _Status
    rejection_reason: _RejectionReason | None = None
