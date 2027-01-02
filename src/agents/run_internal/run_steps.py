"""
Internal step/result data structures used by the run loop orchestration.
These types are not part of the public SDK surface.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from openai.types.responses import ResponseComputerToolCall, ResponseFunctionToolCall
from openai.types.responses.response_output_item import LocalShellCall, McpApprovalRequest

from .._function_tool_arguments import FunctionToolApproval
from .._tool_identity import MCPOmissions, MCPToolBinding, normalize_mcp_arguments
from ..agent import Agent, ToolsToFinalOutputResult
from ..guardrail import OutputGuardrailResult
from ..handoffs import Handoff
from ..items import (
    HandoffOutputItem,
    ModelResponse,
    RunItem,
    ToolApprovalItem,
    ToolCallOutputItem,
    TResponseInputItem,
)
from ..tool import (
    ApplyPatchTool,
    ComputerTool,
    CustomTool,
    FunctionTool,
    HostedMCPTool,
    LocalShellTool,
    ShellTool,
)
from ..tool_guardrails import ToolInputGuardrailResult, ToolOutputGuardrailResult
from .items import NestedHistoryOwnedItem

__all__ = [
    "QueueCompleteSentinel",
    "QUEUE_COMPLETE_SENTINEL",
    "NOT_FINAL_OUTPUT",
    "ToolRunHandoff",
    "ToolRunFunction",
    "ToolRunComputerAction",
    "ToolRunCustom",
    "ToolRunMCPApprovalRequest",
    "ToolRunLocalShellCall",
    "ToolRunShellCall",
    "ToolRunApplyPatchCall",
    "ToolRunFunctionNotFound",
    "ProcessedResponse",
    "NextStepHandoff",
    "NextStepFinalOutput",
    "NextStepRunAgain",
    "NextStepInterruption",
    "SingleStepResult",
]


class QueueCompleteSentinel:
    """Sentinel used to signal completion when streaming run loop results."""


QUEUE_COMPLETE_SENTINEL = QueueCompleteSentinel()

NOT_FINAL_OUTPUT = ToolsToFinalOutputResult(is_final_output=False, final_output=None)


@dataclass
class ToolRunHandoff:
    handoff: Handoff
    tool_call: ResponseFunctionToolCall


@dataclass
class ToolRunFunction:
    tool_call: ResponseFunctionToolCall
    function_tool: FunctionTool
    _approval_evaluation: FunctionToolApproval | None = dataclasses.field(default=None, repr=False)

    _sibling_fork: dict[str, str] = dataclasses.field(
        default_factory=dict, repr=False, kw_only=True
    )
    omitted_mcp_arguments: MCPOmissions = dataclasses.field(
        default_factory=dict, init=False, repr=False
    )

    def __post_init__(self) -> None:
        # Plan approvals, guardrails and dispatch from the same call without editing model history.
        arguments = normalize_mcp_arguments(
            self.function_tool._mcp_server_ref, self.tool_call.arguments, self.omitted_mcp_arguments
        )
        if arguments != self.tool_call.arguments:
            self.tool_call = self.tool_call.model_copy(update={"arguments": arguments})


@dataclass
class ToolRunFunctionNotFound:
    tool_call: ResponseFunctionToolCall
    tool_name: str


@dataclass
class ToolRunComputerAction:
    tool_call: ResponseComputerToolCall
    computer_tool: ComputerTool[Any]


@dataclass
class ToolRunCustom:
    tool_call: Any
    custom_tool: CustomTool


@dataclass
class ToolRunMCPApprovalRequest:
    request_item: McpApprovalRequest
    mcp_tool: HostedMCPTool


@dataclass
class ToolRunLocalShellCall:
    tool_call: LocalShellCall
    local_shell_tool: LocalShellTool


@dataclass(frozen=True)
class _NativeToolBinding:
    """Transient authority captured before a native call can pause for approval."""

    tool: ShellTool | ApplyPatchTool
    handler: Any
    needs_approval: Any
    on_approval: Any
    configuration: str
    name: str
    output_handler: Any

    @staticmethod
    def capture(tool: ShellTool | ApplyPatchTool) -> _NativeToolBinding:
        return _NativeToolBinding(
            tool=tool,
            handler=tool.executor if isinstance(tool, ShellTool) else tool.editor,
            needs_approval=tool.needs_approval,
            on_approval=tool.on_approval,
            name=tool.name,
            configuration=json.dumps(
                (tool.name, tool.allowed_callers, tool.environment)
                if isinstance(tool, ShellTool)
                else (tool.name, tool.allowed_callers),
                sort_keys=True,
            ),
            output_handler=None if isinstance(tool, ShellTool) else tool.custom_data_extractor,
        )

    def matches(self, tool: ShellTool | ApplyPatchTool | None) -> bool:
        if tool is None or tool is not self.tool:
            return False
        current = self.capture(tool)
        return (
            current.handler is self.handler
            and current.needs_approval is self.needs_approval
            and current.on_approval is self.on_approval
            and current.output_handler is self.output_handler
            and current.configuration == self.configuration
        )


@dataclass
class ToolRunShellCall:
    tool_call: Any
    shell_tool: ShellTool
    _binding: _NativeToolBinding = dataclasses.field(init=False, repr=False, compare=False)

    _validate_binding: Callable[[], None] | None = dataclasses.field(
        default=None, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        self._binding = _NativeToolBinding.capture(self.shell_tool)


@dataclass
class ToolRunApplyPatchCall:
    tool_call: Any
    apply_patch_tool: ApplyPatchTool
    _binding: _NativeToolBinding = dataclasses.field(init=False, repr=False, compare=False)

    _validate_binding: Callable[[], None] | None = dataclasses.field(
        default=None, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        self._binding = _NativeToolBinding.capture(self.apply_patch_tool)


@dataclass
class ProcessedResponse:
    new_items: list[RunItem]
    handoffs: list[ToolRunHandoff]
    functions: list[ToolRunFunction]
    computer_actions: list[ToolRunComputerAction]
    local_shell_calls: list[ToolRunLocalShellCall]
    shell_calls: list[ToolRunShellCall]
    apply_patch_calls: list[ToolRunApplyPatchCall]
    tools_used: list[str]  # Names of all tools used, including hosted tools
    mcp_approval_requests: list[ToolRunMCPApprovalRequest]  # Only requests with callbacks
    interruptions: list[ToolApprovalItem]  # Tool approval items awaiting user decision
    function_tools_not_found: list[ToolRunFunctionNotFound] = dataclasses.field(
        default_factory=list
    )
    custom_tool_calls: list[ToolRunCustom] = dataclasses.field(default_factory=list)
    mcp_tool_bindings: dict[str, MCPToolBinding] = dataclasses.field(default_factory=dict)
    # Original invocation recipients, independent of the currently available callables.
    tool_output_guardrail_result_start: int | None = None
    # First checkpointed tool output guardrail result owned by this response.
    skill_script_selections: dict[str, str] = dataclasses.field(default_factory=dict)
    # Selection belongs to an invocation, independently of the approval decision.

    # A failed scoped plan may owe the public history an entire accepted
    # response or just its local outputs. The two histories show what is still due.
    _pending_publication: Literal["outputs", "response"] | None = dataclasses.field(
        default=None, init=False, repr=False, compare=False
    )

    # A resumed transfer can be confirmed while its notification is being
    # interrupted. Retain its destination only when it can use the input as is.
    _prepared_transfer: HandoffOutputItem | None = dataclasses.field(
        default=None, init=False, repr=False, compare=False
    )

    def _queued_calls(self) -> list[object]:
        """Return the invocation payloads the runner checks on resume, including duplicates."""
        return [
            *(run.tool_call for run in self.functions),
            *(run.tool_call for run in self.handoffs),
            *(run.tool_call for run in self.computer_actions),
            *(run.tool_call for run in self.custom_tool_calls),
            *(run.tool_call for run in self.local_shell_calls),
            *(run.tool_call for run in self.shell_calls),
            *(run.tool_call for run in self.apply_patch_calls),
            *(run.request_item for run in self.mcp_approval_requests),
            *(run.tool_call for run in self.function_tools_not_found),
        ]

    def _published(self) -> ProcessedResponse:
        """A newly offered approval owns an ordinary, published continuation."""
        # Retire init=False retry fields on the new checkpoint only.
        return dataclasses.replace(self) if self._pending_publication is not None else self

    def has_tools_or_approvals_to_run(self) -> bool:
        # Handoffs, functions and computer actions need local processing
        # Hosted tools have already run, so there's nothing to do.
        return any(
            [
                self.handoffs,
                self.functions,
                self.computer_actions,
                self.custom_tool_calls,
                self.local_shell_calls,
                self.shell_calls,
                self.apply_patch_calls,
                self.mcp_approval_requests,
                self.function_tools_not_found,
            ]
        )

    def has_interruptions(self) -> bool:
        """Check if there are tool calls awaiting approval."""
        return len(self.interruptions) > 0


@dataclass
class NextStepHandoff:
    new_agent: Agent[Any]


@dataclass
class NextStepFinalOutput:
    output: Any
    accepts_followup: bool = False
    """A valid model answer can be followed by live input. Explicit stops cannot."""


@dataclass
class NextStepRunAgain:
    checkpoint_reason: str | None = None
    """Why the provider paused before the next model call, if it did."""

    renewal_input_id: str | None = None
    """The local renewal admitted for this pause before a failed dispatch."""


@dataclass
class NextStepInterruption:
    """Represents an interruption in the agent run due to tool approval requests."""

    interruptions: list[ToolApprovalItem]
    """The list of tool calls awaiting approval."""

    response_accepted: bool = False
    """Whether the server accepted a response whose local processing is still incomplete."""

    llm_end_hooks_started: bool = True
    """Whether response-end hooks started before the interruption was persisted."""

    awaiting_session_write: bool = False
    """Whether these new approvals still await their first Session save."""


@dataclass
class SingleStepResult:
    original_input: str | list[TResponseInputItem]
    """The input items i.e. the items before run() was called. May be mutated by handoff input
    filters."""

    model_response: ModelResponse
    """The model response for the current step."""

    pre_step_items: list[RunItem]
    """Items generated before the current step."""

    new_step_items: list[RunItem]
    """Items generated during this current step."""

    next_step: NextStepHandoff | NextStepFinalOutput | NextStepRunAgain | NextStepInterruption
    """The next step to take."""

    tool_input_guardrail_results: list[ToolInputGuardrailResult]
    """Tool input guardrail results from this step."""

    tool_output_guardrail_results: list[ToolOutputGuardrailResult]
    """Tool output guardrail results from this step."""

    session_step_items: list[RunItem] | None = None
    """Full unfiltered items for session history. When set, these are used instead of
    new_step_items for session saving and generated_items property."""

    handoff_input_filtered: bool = False
    """Whether a ``Handoff.input_filter`` ran while resolving this step. A filter's
    authority over session history covers the turn it filtered, so held settlement
    consults this to know whether an absent output was removed on purpose."""

    nested_history_owned_items: list[NestedHistoryOwnedItem] | None = None
    """Items moved verbatim into SDK-default nested history for this handoff.

    ``None`` means this step did not replace handoff history. A list means the handoff rewrote
    history, so prior ownership must be reconciled against the new input before adding these items.
    """

    output_guardrail_results: list[OutputGuardrailResult] = dataclasses.field(default_factory=list)
    """Output guardrail results (populated when a final output is produced)."""

    processed_response: ProcessedResponse | None = None
    """The processed model response. This is needed for resuming from interruptions."""

    has_recovered_items: bool = False
    """Whether this step delivers items checkpointed before a failed callback."""

    def continuation_step(
        self, *, resuming: bool, with_session: bool, fresh_stream: bool = False
    ) -> NextStepRunAgain | NextStepInterruption | None:
        """Keep the step a caller must resume if saving this turn fails."""
        if with_session and isinstance(self.next_step, NextStepInterruption):
            # A fresh stream can export a checkpoint even if only the approval call failed to save.
            if fresh_stream or (
                resuming
                and any(isinstance(item, ToolCallOutputItem) for item in self.new_step_items)
            ):
                return dataclasses.replace(self.next_step, awaiting_session_write=True)
        if isinstance(self.next_step, NextStepRunAgain):
            return self.next_step if resuming or self.next_step.checkpoint_reason else None
        if resuming and isinstance(self.next_step, NextStepHandoff):
            return NextStepRunAgain()
        return None

    @property
    def pause_step(self) -> NextStepInterruption | NextStepRunAgain | None:
        """Both kinds of pause return control to the caller. Only approvals need a decision."""
        if isinstance(self.next_step, NextStepInterruption):
            return self.next_step
        if isinstance(self.next_step, NextStepRunAgain) and self.next_step.checkpoint_reason:
            return self.next_step
        return None

    @property
    def generated_items(self) -> list[RunItem]:
        """Items generated during the agent run (i.e. everything generated after
        `original_input`). Uses session_step_items when available for full observability."""
        items = (
            self.session_step_items if self.session_step_items is not None else self.new_step_items
        )
        return self.pre_step_items + items
