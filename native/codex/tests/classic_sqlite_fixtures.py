"""Readable v0.26.2 SQLite conversation fixture from the released writer's SQL dump."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

# The unmodified v0.26.2 Runner and SQLiteSession at commit
# 24c238d28c9910d78d6166a91ddb3cc3c3b2efd0 produced two turns and one completed call.
# DDL, IDs, JSON field order and timestamps match that fixture's SQL dump.
_SCHEMA = r"""CREATE TABLE agent_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                message_data TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (session_id) REFERENCES agent_sessions (session_id)
                    ON DELETE CASCADE
            );
CREATE TABLE agent_sessions (
                session_id TEXT PRIMARY KEY,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
CREATE INDEX idx_agent_messages_session_id
            ON agent_messages (session_id, id)
        ;"""

_TIMESTAMP = "2026-12-05 21:52:19"
_MESSAGES = (
    ("invoice", {"content": "Which invoice did we visit?", "role": "user"}),
    (
        "invoice",
        {
            "arguments": '{"number":35}',
            "call_id": "seed",
            "name": "visit",
            "type": "function_call",
            "id": "seed",
        },
    ),
    ("invoice", {"call_id": "seed", "output": "invoice-35", "type": "function_call_output"}),
    (
        "invoice",
        {
            "id": "scripted-message",
            "content": [
                {
                    "annotations": [],
                    "text": "Recorded the invoice.",
                    "type": "output_text",
                    "logprobs": [],
                }
            ],
            "role": "assistant",
            "status": "completed",
            "type": "message",
        },
    ),
    ("invoice", {"content": "Which number?", "role": "user"}),
    (
        "invoice",
        {
            "id": "followup-message",
            "content": [
                {
                    "annotations": [],
                    "text": "Invoice 35.",
                    "type": "output_text",
                    "logprobs": [],
                }
            ],
            "role": "assistant",
            "status": "completed",
            "type": "message",
        },
    ),
    ("other", {"role": "user", "content": "Not selected"}),
)


def historical_file(path: Path) -> Path:
    """Create the released fixture's schema and exact rows in a new temporary file."""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(_SCHEMA)
        db.executemany(
            "INSERT INTO agent_sessions VALUES (?, ?, ?)",
            [(key, _TIMESTAMP, _TIMESTAMP) for key in ("invoice", "other")],
        )
        db.executemany(
            "INSERT INTO agent_messages VALUES (?, ?, ?, ?)",
            [
                (number, key, json.dumps(item), _TIMESTAMP)
                for number, (key, item) in enumerate(_MESSAGES, 1)
            ],
        )
    return path


# The same released Runner paused on needs_approval, serialized RunState, then
# restored it and executed one effect after a real RunState.approve decision.
# These ordered records and the timestamp are copied from those SQL dumps.

_APPROVAL_TIMESTAMP = "2026-12-05 23:49:37"
_APPROVAL_MESSAGES = (
    {"content": "Visit invoice 35.", "role": "user"},
    {
        "arguments": '{"number":35}',
        "call_id": "seed",
        "name": "visit",
        "type": "function_call",
        "id": "seed",
    },
    {"call_id": "seed", "output": "invoice-35", "type": "function_call_output"},
    {
        "id": "scripted-message",
        "content": [
            {
                "annotations": [],
                "text": "Recorded invoice 35.",
                "type": "output_text",
                "logprobs": [],
            }
        ],
        "role": "assistant",
        "status": "completed",
        "type": "message",
    },
)


def approval_file(path: Path, *, completed: bool) -> Path:
    """Recreate released SQLite before or after a real saved approval resumes."""
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(_SCHEMA)
        db.execute(
            "INSERT INTO agent_sessions VALUES (?, ?, ?)",
            ("invoice", _APPROVAL_TIMESTAMP, _APPROVAL_TIMESTAMP),
        )
        messages = _APPROVAL_MESSAGES if completed else _APPROVAL_MESSAGES[:2]
        db.executemany(
            "INSERT INTO agent_messages VALUES (?, ?, ?, ?)",
            [
                (index, "invoice", json.dumps(item), _APPROVAL_TIMESTAMP)
                for index, item in enumerate(messages, 1)
            ],
        )
    return path


async def completed_history_file(path: Path, kind: str):
    """Write complete v0-layout conversations with the retained Classic public SDK."""
    from openai_agents.classic import Agent, RunConfig, Runner, SQLiteSession, function_tool
    from openai_agents.classic.testing import ScriptedModel, assistant_message, function_call
    from openai_agents.classic.tracing import set_trace_provider, setup as trace_setup
    from openai_agents.classic.tracing.provider import DefaultTraceProvider

    previous_provider = trace_setup.GLOBAL_TRACE_PROVIDER
    provider = DefaultTraceProvider()
    set_trace_provider(provider)
    effects = []

    @function_tool
    def visit(number: int) -> str:
        effects.append(number)
        return f"invoice-{number}"

    session = SQLiteSession("invoice", path)
    try:
        if kind in ("tool_final", "tool_then_users"):
            model = ScriptedModel([[function_call("visit", {"number": 35}, call_id="seed")]])
            agent = Agent(
                name="fixture", model=model, tools=[visit], tool_use_behavior="stop_on_first_tool"
            )
            result = await Runner.run(
                agent,
                "Visit invoice 35.",
                session=session,
                run_config=RunConfig(tracing_disabled=True),
            )
            assert result.final_output == "invoice-35" and not result.interruptions
            assert effects == [35]
            model.assert_complete()
        if kind in ("multiple_users", "tool_then_users"):
            model = ScriptedModel([[assistant_message("Invoice 35.")]])
            result = await Runner.run(
                Agent(name="fixture", model=model),
                [
                    {"role": "user", "content": "Remember invoice 35."},
                    {"role": "user", "content": "Which invoice?"},
                ],
                session=session,
                run_config=RunConfig(tracing_disabled=True),
            )
            assert result.final_output == "Invoice 35." and not result.interruptions
            assert effects == ([] if kind == "multiple_users" else [35])
            model.assert_complete()
        return await session.get_items()
    finally:
        session.close()
        provider.shutdown()
        trace_setup.GLOBAL_TRACE_PROVIDER = previous_provider
