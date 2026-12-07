"""Reconstruct interrupted direct calls from SQLite checkpoints and checked receipts."""

from copy import deepcopy
from typing import Any

from openai_agents.codex.errors import RunError
from openai_agents.codex.result import ConversationState

# Older readers must reject checkpoints that require effect reconciliation.
_VERSION = 9


def _invalid() -> RunError:
    return RunError("Invalid tool recovery checkpoint", code="invalid_state")


def _read(state: ConversationState) -> dict[str, Any] | None:
    recovery = state.get("sdk_recovery")
    if recovery is None:
        if state.get("version") == _VERSION:
            raise _invalid()
        return None
    if (
        state.get("version") != _VERSION
        or not isinstance(recovery, dict)
        or recovery.get("version") != 1
        or not isinstance(recovery.get("turn_id"), str)
        or not isinstance(recovery.get("calls"), dict)
        or type(recovery.get("state_version")) is not int
    ):
        raise _invalid()
    for call_id, call in recovery["calls"].items():
        if (
            not isinstance(call_id, str)
            or not isinstance(call, dict)
            or not isinstance(call.get("name"), str)
            or not isinstance(call.get("arguments"), dict)
        ):
            raise _invalid()
        if "output" in call:
            output = call["output"]
            if (
                not isinstance(output, dict)
                or type(output.get("success")) is not bool
                or not isinstance(output.get("contentItems"), list)
            ):
                raise _invalid()
    return recovery


def progress(
    state: dict[str, Any], turn_id: str, previous: ConversationState | None
) -> ConversationState:
    """Keep durable receipts when a later native checkpoint advances the same turn."""
    result = ConversationState(deepcopy(state))
    prior = _read(previous) if previous is not None else None
    result["sdk_recovery"] = {
        "version": 1,
        "turn_id": turn_id,
        "state_version": result["version"],
        "calls": deepcopy(prior["calls"]) if prior and prior["turn_id"] == turn_id else {},
    }
    result["version"] = _VERSION
    return result


def has_unknown(state: ConversationState) -> bool:
    recovery = _read(state)
    return recovery is not None and any("output" not in call for call in recovery["calls"].values())


def check(state: ConversationState) -> dict[str, Any] | None:
    """Check recovery requirements without copying or changing the checkpoint."""
    recovery = _read(state)
    if recovery is None:
        return None
    unknown = [
        {"call_id": key, "name": call["name"], "arguments": deepcopy(call["arguments"])}
        for key, call in recovery["calls"].items()
        if "output" not in call
    ]
    if unknown:
        raise RunError(
            "A tool may have run. Reconcile its outcome with storage.resolve_tool() "
            "before resuming.",
            code="tool_outcome_unknown",
            details={"turn_id": recovery["turn_id"], "calls": unknown},
        )
    return recovery


def restore(state: ConversationState) -> ConversationState:
    """Normalize a private bridge copy; Rust restores results using native history types."""
    recovery = check(state)
    if recovery is None:
        return state
    result = ConversationState(deepcopy(state))
    # Only the native bridge consumes this normalized copy. Keep the recovery
    # envelope so Rust can reconcile receipts using its own history types.
    result["version"] = recovery["state_version"]
    return result
