"""Data carried by RunState when an installed check must survive a pause."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, field_validator

from ._tool_invocation import fingerprint_tool_payload

if TYPE_CHECKING:
    from .agent import Agent
    from .exceptions import PluginError
    from .tool import FunctionTool

_Name = Annotated[StrictStr, Field(pattern=r"\S")]
_CallId = Annotated[StrictStr, Field(min_length=1)]
_Digest = Annotated[StrictStr, Field(pattern=r"^[a-f0-9]{64}$")]
_RequestId = Annotated[StrictStr, Field(pattern=r"^[a-f0-9]{32}$")]


class _Saved(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def _signature(agent: Agent[Any]) -> str:
    from ._run_state_agent_identity import _agent_identity_signature

    return sha256(_agent_identity_signature(agent).encode("utf-8", "surrogatepass")).hexdigest()


class HandoffAgentRef(_Saved):
    """Identify a selected handoff agent without relying on graph traversal order."""

    name: StrictStr
    signature: _Digest | None

    @classmethod
    def capture(
        cls, root: Agent[Any] | None, agents: Mapping[str, Agent[Any]], selected: Agent[Any]
    ) -> HandoffAgentRef | None:
        if root is None or selected is root:
            return None
        peers = [a for a in agents.values() if a is not root and a.name == selected.name]
        if not any(a is selected for a in peers):
            return None
        if len(peers) == 1:
            return cls(name=selected.name, signature=None)
        from ._run_state_agent_identity import _get_ambiguous_agent_ids

        if id(selected) in _get_ambiguous_agent_ids(root):
            return None
        return cls(name=selected.name, signature=_signature(selected))

    def resolve(self, root: Agent[Any], agents: Mapping[str, Agent[Any]]) -> Agent[Any] | None:
        peers = [a for a in agents.values() if a is not root and a.name == self.name]
        if self.signature is not None:
            peers = [a for a in peers if _signature(a) == self.signature]
        return peers[0] if len(peers) == 1 else None


class RequiredCheck(_Saved):
    required: _Name
    publisher: _Name
    hook: StrictStr
    owner: HandoffAgentRef | None
    """When absent, the app must supply the binding at this run's entry point."""

    @field_validator("hook")
    @classmethod
    def _known_hook(cls, value: str) -> str:
        from .plugins import _CHECK_HOOKS

        if value not in _CHECK_HOOKS:
            raise ValueError("Unknown required plugin check.")
        return value


class Reviewer(_Saved):
    publisher: _Name
    required: _Name | None


class ReviewForm(_Saved):
    """Identify the review this particular customer was shown."""

    request_id: _RequestId = Field(repr=False)
    reviewers: tuple[_Name, ...] = Field(min_length=1)


def reviewed_arguments(call: Any, fail: Callable[[str], PluginError]) -> str:
    arguments = (
        call.get("arguments") if isinstance(call, Mapping) else getattr(call, "arguments", None)
    )
    if not isinstance(arguments, str):
        raise fail("Tool review requires a function call with string arguments.")
    return arguments


def _arguments_digest(call: Any, fail: Callable[[str], PluginError]) -> str:
    # A manual FunctionTool receives the original string, including duplicate JSON keys.
    arguments = reviewed_arguments(call, fail)
    return sha256(arguments.encode("utf-8", errors="surrogatepass")).hexdigest()


def _local_definition(tool: FunctionTool) -> str:
    try:
        return fingerprint_tool_payload(
            {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.params_json_schema,
            }
        )
    except Exception:
        pass
    from .run_internal.plugin_scope import plugin_failure

    raise plugin_failure(
        "Supply a JSON schema and description for the tool before requesting review."
    )


class ToolReview(_Saved):
    """Additional consent required for one entry in the native invocation ledger."""

    reviewers: tuple[Reviewer, ...] = Field(min_length=1)
    arguments_digest: _Digest = Field(repr=False)
    definition_digest: _Digest = Field(repr=False)
    local_mcp: StrictBool
    request_id: _RequestId = Field(repr=False)
    approved: StrictBool

    def on_form(self) -> ReviewForm:
        names = tuple(dict.fromkeys(r.publisher for r in self.reviewers))
        return ReviewForm(request_id=self.request_id, reviewers=names)

    @property
    def mcp_definition(self) -> str | None:
        return self.definition_digest if self.local_mcp else None

    def validate_call(self, call: Any, fail: Callable[[str], PluginError]) -> None:
        if _arguments_digest(call, fail) != self.arguments_digest:
            raise fail("The reviewed tool arguments changed. Request a new tool call.")

    def validate_definition(self, tool: FunctionTool) -> None:
        # The native MCP transport checks the discovered definition before sending.
        if not self.local_mcp and self.definition_digest != _local_definition(tool):
            from .run_internal.plugin_scope import plugin_failure

            raise plugin_failure(
                "The reviewed tool definition changed before dispatch. Request a new tool call."
            )

    @classmethod
    def request(
        cls,
        call: Any,
        tool: FunctionTool,
        reviewers: tuple[Reviewer, ...],
        previous: ToolReview | None,
    ) -> ToolReview:
        from .run_internal.plugin_scope import plugin_failure

        local_mcp = tool._mcp_tool_binding is not None
        if not local_mcp:
            definition = _local_definition(tool)
        elif previous is not None and previous.local_mcp:
            # The resume planner already matched today's recipient to this binding.
            definition = previous.definition_digest
        else:
            from .mcp.util import _discovered_definition_digest

            definition = _discovered_definition_digest(tool)
        if previous is not None:
            previous.validate_call(call, plugin_failure)
            if (
                previous.local_mcp == local_mcp
                and previous.definition_digest == definition
                and set(reviewers).issubset(previous.reviewers)
            ):
                return previous
            reviewers = tuple(dict.fromkeys((*previous.reviewers, *reviewers)))
        return cls(
            reviewers=reviewers,
            arguments_digest=_arguments_digest(call, plugin_failure),
            definition_digest=definition,
            local_mcp=local_mcp,
            request_id=uuid4().hex,
            approved=False,
        )


class SavedPluginChecks(_Saved):
    active_agent: HandoffAgentRef | None
    """None means the starting agent still owns the work."""

    requirements: tuple[RequiredCheck, ...]
    reviews: dict[_CallId, ToolReview]
    reviewed_delegations: tuple[_CallId, ...]
    """Open calls that still owe a result from a delegate that requested review."""
