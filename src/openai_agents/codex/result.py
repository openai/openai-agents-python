import json
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal, cast

from openai_agents.codex.items import RunItem
from openai_agents.codex.usage import Usage


class ConversationState(dict[str, Any]):
    """Conversation history through a completed or interrupted turn.

    A version-4 progress envelope holds read-only sdk_progress observations and
    the original portable snapshot under sdk_native_state, including its version.
    Inspect it with Session.resume(), without executing or retrying uncertain work.
    """

    @property
    def thread_id(self) -> str:
        return cast(str, self["thread_id"])

    @property
    def session_id(self) -> str:
        return cast(str, self.get("session_id", self.thread_id))

    @property
    def codex_revision(self) -> str | None:
        """Codex commit that produced this snapshot, or None for older snapshots."""
        return self.get("codex_revision")

    def to_json(self) -> str:
        """Serialize the snapshot for storage or transfer."""
        return json.dumps(self, allow_nan=False)

    @classmethod
    def from_json(cls, data: str | bytes) -> "ConversationState":
        """Load a snapshot. The engine validates the history when resuming."""
        state = json.loads(data)
        if (
            not isinstance(state, dict)
            or not isinstance(state.get("thread_id"), str)
            or ("session_id" in state and not isinstance(state["session_id"], str))
            or type(state.get("version")) is not int
            or not isinstance(state.get("items"), list)
            or ("codex_revision" in state and not isinstance(state["codex_revision"], str))
        ):
            raise ValueError("Invalid conversation state")
        return cls(state)


@dataclass(kw_only=True)
class RunResult:
    """Output of one completed turn."""

    api_type: ClassVar[str] = "agent.session.turn.completed"

    turn_id: str
    final_output: str | None
    """The final assistant message, if the turn produced one."""

    new_items: list[RunItem]
    """Completed items from this turn, in stream order."""

    usage: Usage

    state: ConversationState = field(repr=False)
    """Snapshot through the end of this turn, ready to pass to another run."""

    type: Literal["result"] = field(default="result", init=False)

    @property
    def session_id(self) -> str:
        return self.state.session_id

    @property
    def output_text(self) -> str | None:
        return self.final_output

    @property
    def items(self) -> list[RunItem]:
        return self.new_items


TurnResult = RunResult
"""Deprecated. Use `RunResult`."""
