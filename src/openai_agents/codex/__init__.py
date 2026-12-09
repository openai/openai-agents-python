"""Python Agents SDK backed by the embedded Codex engine."""

from typing import TYPE_CHECKING, Any

from openai_agents.codex.agent import Agent, Reasoning, Runner, SubagentRole
from openai_agents.codex.approvals import ApprovalHandler, ApprovalPolicy, ApprovalRequest
from openai_agents.codex.audio import WavInput
from openai_agents.codex.chat_completions import ChatCompletionsProvider
from openai_agents.codex.engine import Engine, codex_version
from openai_agents.codex.environment import Environment, LocalEnvironment
from openai_agents.codex.errors import EngineError, MaxTurnsExceeded, RunError, ToolError
from openai_agents.codex.events import (
    CommandOutputDelta,
    GuardianAssessment,
    HookCompleted,
    HookStarted,
    ItemCompleted,
    ItemStarted,
    PlanDelta,
    ReasoningSummaryDelta,
    ResponseCompleted,
    RunEvent,
    RunRetrying,
    RunWarning,
    TextDelta,
    TurnStarted,
)
from openai_agents.codex.hooks import (
    Hook,
    HookEvent,
    ModelRequest,
    ModelResponse,
    RunHooks,
    ToolArgumentsDelta,
    ToolInvocation,
)
from openai_agents.codex.input_guardrail import UserInputGuardrail
from openai_agents.codex.items import (
    CommandExecutionItem,
    ContextCompactionItem,
    FileChange,
    FileChangeItem,
    ImageViewItem,
    MessageItem,
    PlanItem,
    ReasoningItem,
    RunItem,
    ToolCallItem,
    ToolCallOutputItem,
    UnknownItem,
    WebSearchItem,
)
from openai_agents.codex.model_input import ModelInput, ModelInputFilter
from openai_agents.codex.output_guardrail import FinalOutputGuardrail
from openai_agents.codex.provider import (
    CallbackProvider,
    ChatGPTProvider,
    ModelProvider,
    ResponsesProvider,
)
from openai_agents.codex.result import ConversationState, RunResult, TurnResult
from openai_agents.codex.sandbox import Sandbox, local_sandbox
from openai_agents.codex.session import Session
from openai_agents.codex.skills import Skill
from openai_agents.codex.sqlite import SQLiteSessionStorage
from openai_agents.codex.store import (
    ConversationStore,
    InMemorySessionStorage,
    SessionNotFound,
    SessionStorage,
    StoredConversation,
)
from openai_agents.codex.stream import TurnStream
from openai_agents.codex.tool import FunctionTool, Tool, WebSearchTool, function_tool
from openai_agents.codex.usage import ResponseUsage, TokenUsage, Usage

from .version import __version__

if TYPE_CHECKING:
    from openai_agents.classic.tool_guardrails import ToolGuardrailFunctionOutput


def __getattr__(name: str) -> Any:
    # Keep the classic runner out of the import path for unguarded runs.
    if name == "ToolGuardrailFunctionOutput":
        from openai_agents.classic.tool_guardrails import ToolGuardrailFunctionOutput

        globals()[name] = ToolGuardrailFunctionOutput
        return ToolGuardrailFunctionOutput
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "__version__",
    "Agent",
    "SubagentRole",
    "ApprovalHandler",
    "ApprovalPolicy",
    "ApprovalRequest",
    "CommandExecutionItem",
    "CommandOutputDelta",
    "ContextCompactionItem",
    "ConversationState",
    "ConversationStore",
    "Engine",
    "Environment",
    "LocalEnvironment",
    "EngineError",
    "FileChange",
    "FileChangeItem",
    "FinalOutputGuardrail",
    "FunctionTool",
    "GuardianAssessment",
    "Hook",
    "HookCompleted",
    "HookEvent",
    "HookStarted",
    "ImageViewItem",
    "ItemCompleted",
    "ItemStarted",
    "MessageItem",
    "MaxTurnsExceeded",
    "ModelProvider",
    "ResponsesProvider",
    "ChatGPTProvider",
    "ChatCompletionsProvider",
    "CallbackProvider",
    "WavInput",
    "ModelInput",
    "ModelInputFilter",
    "ModelRequest",
    "ModelResponse",
    "PlanDelta",
    "PlanItem",
    "Reasoning",
    "ReasoningItem",
    "ReasoningSummaryDelta",
    "ResponseCompleted",
    "ResponseUsage",
    "RunError",
    "RunEvent",
    "RunHooks",
    "ToolArgumentsDelta",
    "RunItem",
    "RunResult",
    "RunRetrying",
    "Runner",
    "RunWarning",
    "Sandbox",
    "Session",
    "SessionStorage",
    "Skill",
    "SQLiteSessionStorage",
    "InMemorySessionStorage",
    "SessionNotFound",
    "StoredConversation",
    "TextDelta",
    "TokenUsage",
    "Tool",
    "ToolCallItem",
    "ToolCallOutputItem",
    "ToolError",
    "ToolGuardrailFunctionOutput",
    "ToolInvocation",
    "TurnResult",
    "TurnStream",
    "TurnStarted",
    "UnknownItem",
    "Usage",
    "UserInputGuardrail",
    "WebSearchItem",
    "WebSearchTool",
    "codex_version",
    "function_tool",
    "local_sandbox",
]
