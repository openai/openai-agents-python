"""Defer a durable turn's native context until the SDK opens a new session."""

from __future__ import annotations

import hashlib
import json
from pathlib import PurePath
from typing import TYPE_CHECKING, Any

from openai_agents.codex.errors import RunError

if TYPE_CHECKING:
    from openai_agents.codex.engine import Engine

_Row = dict[str, Any]
_CHAT = "internal_chat_message_metadata_passthrough"


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _digest(rows: list[_Row]) -> str:
    # The workflow already keeps the full turn start from the first response.
    return hashlib.sha256(_json([rows[0], *rows[2:]]).encode()).hexdigest()


def defer_context(state: _Row) -> None:
    """Keep the original volatile fields and a check on every omitted field."""
    rows = state["items"]
    end = next((i + 1 for i, r in enumerate(rows) if r["type"] == "turn_context"), 0)
    prefix = rows[:end]
    if (
        end < 4
        or state["version"] != 1
        or "children" in state
        or prefix[0]["type"] != "session_meta"
        or prefix[1]["type"] != "event_msg"
        or prefix[1]["payload"].get("type") != "task_started"
        or prefix[-2]["type"] != "world_state"
        or any(row["type"] != "response_item" for row in prefix[2:-2])
    ):
        raise RunError("Unsupported initial turn context", code="unsupported_step")
    header = prefix[0]["payload"]
    world = prefix[-2]["payload"]["state"]
    messages = [row["payload"] for row in prefix[2:-2]]
    state["_step_context"] = {
        "sha256": _digest(prefix),
        "direct_functions": True,
        "cwd": header["cwd"],
        "window": header["context_window"],
        "date": world["environments"]["current_date"],
        "permissions": world["permissions"]["instructions"],
        "messages": [
            [m["id"], m[_CHAT]["turn_id"], m[_CHAT]["create_time"]] if _CHAT in m else [m["id"]]
            for m in messages
        ],
    }
    # Version 0 is private to this experiment. Older readers must reject it.
    state["version"] = 0
    state["items"] = [prefix[1], *rows[end:]] if rows[end:] else []


def _restore_facts(rows: list[_Row], facts: _Row) -> list[_Row]:
    # Rebind only the historical rows. Never use a recorded path to create a
    # directory or configure the live executor. Check the entire result below.
    cwd = rows[0]["payload"]["cwd"]
    saved = facts["cwd"]
    if not isinstance(saved, str) or not saved or not cwd:
        raise ValueError("Invalid historical path")
    rows = json.loads(_json(rows).replace(_json(cwd)[1:-1], _json(saved)[1:-1]))
    world = rows[-2]["payload"]["state"]
    date = world["environments"]["current_date"]
    world["environments"]["current_date"] = facts["date"]
    world["permissions"]["instructions"] = facts["permissions"]
    for row, (identity, *timing) in zip(rows[2:-2], facts["messages"], strict=True):
        msg = row["payload"]
        msg["id"] = identity
        if timing:
            turn, created = timing
            msg[_CHAT].update(turn_id=turn, create_time=created)
        for part in msg.get("content", ()):
            text = part["text"]
            if text.startswith("<environment_context>"):
                part["text"] = text.replace(
                    f"<current_date>{date}</current_date>",
                    f"<current_date>{facts['date']}</current_date>",
                )
            elif text.startswith("<permissions instructions>"):
                part["text"] = text.replace(
                    f"`{PurePath(cwd).parent}`", f"`{PurePath(saved).parent}`"
                )
    if _digest(rows) != facts["sha256"]:
        raise RunError("The original Codex context could not be reproduced", code="invalid_state")
    return rows


async def expand_context(engine: Engine, params: _Row) -> _Row:
    """Rebuild the version-1 prefix when a session opens, without sampling."""
    state = params["state"]
    if (
        type(state.get("version")) is not int
        or state["version"] != 0
        or "sdk_settings" in state
        or "children" in state
        or params.get("subagents")
        or "workspace" in params
        or "sandbox" in params
    ):
        raise RunError("Invalid deferred Codex state", code="invalid_state")
    try:
        facts = state["_step_context"]
        if not isinstance(facts, dict):
            raise ValueError("Invalid context facts")
        # Before direct function declarations, Code Mode kept the base prompt
        # in the recorded prefix. Rebuild that layout only for those snapshots.
        direct_functions = facts.get("direct_functions", False)
        if not isinstance(direct_functions, bool):
            raise ValueError("Invalid function layout")
        start, *rest = state["items"]
        user = next(r for r in rest if r["type"] == "response_item")
        # Only live, caller-supplied settings configure the native worker.
        context = await engine._request(
            "model_step",
            {
                "agent": {**params, "subagents": False, "state": None},
                "input": {"kind": "context", "direct_functions": direct_functions},
                "history": {
                    "thread_id": state["thread_id"],
                    "context_window": facts["window"],
                    "items": [start, user],
                },
            },
        )
        if context["revision"] != state["codex_revision"]:
            raise RunError("Codex build differs from the deferred state", code="invalid_state")
        prefix = _restore_facts(context["items"], facts)
        native = {**state, "version": 1, "items": [prefix[0], start, *prefix[2:], *rest]}
        del native["_step_context"]
        return native
    except (KeyError, TypeError, IndexError, ValueError, StopIteration):
        raise RunError("Invalid deferred Codex state", code="invalid_state") from None
