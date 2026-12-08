"""File-backed storage for sessions shared by workers on one machine."""

import hashlib
import json
import os
import sqlite3
import stat
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import ExitStack, asynccontextmanager, closing
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from openai_agents.codex.agent import Agent

from openai_agents.codex._threads import run_sync
from openai_agents.codex.errors import RunError
from openai_agents.codex.result import ConversationState
from openai_agents.codex.store import StoredConversation, _busy, _validate_id

# An empty lock has no database pages. An all-zero SQLite header marks it as retired.
_RETIRED = bytes(100)


class SQLiteSessionStorage:
    """Persist snapshots in a local database. Workers share the same file path."""

    def __init__(
        self, path: str | os.PathLike[str], *, checkpoint_during_turn: bool = False
    ) -> None:
        """Optionally checkpoint direct main-agent local tools during each turn.

        Checkpointing requires direct tools, disabled native subagents and no
        executor or handoffs. A crash after dispatch can leave an uncertain
        effect. Resume then requires explicit application reconciliation with
        `resolve_tool`, even when reopening without this option. Checked results
        resume under a new prompt without invoking the original handlers again.
        Checkpoints store transformed arguments in JSON form. For example, a
        Python date is stored as an ISO date string. The live tool still gets
        the original Python value.
        Reopen the saved session after an interruption.
        """
        self.checkpoint_during_turn = checkpoint_during_turn
        if os.fspath(path) == ":memory:":
            raise ValueError("Use InMemorySessionStorage for sessions in memory")
        self._path = Path(path).resolve()
        self._locks = self._path.with_name(self._path.name + ".locks")

    @staticmethod
    def _release(gate: sqlite3.Connection, lock: sqlite3.Connection, path: Path) -> None:
        # Closing any descriptor for this file drops the process's POSIX locks.
        with ExitStack() as descriptors, closing(lock):
            gate.execute("BEGIN EXCLUSIVE")
            if sys.platform != "win32":
                # An older worker can open the file before unlink and try to lock
                # it after the name is reused. Make SQLite reject the stale handle
                # while we still own the empty lock file and the gate.
                fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                descriptors.callback(os.close, fd)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size:
                    return
                os.ftruncate(fd, len(_RETIRED))
                path.unlink()
                return

        # Windows prevents removal while any SQLite handle is open.
        try:
            path.unlink()
        except PermissionError as error:
            if error.winerror != 32:  # ERROR_SHARING_VIOLATION
                raise

    def _load(self, stack: ExitStack, key: str) -> StoredConversation:
        self._locks.mkdir(mode=0o700, exist_ok=True)
        path = self._locks / hashlib.sha256(key.encode()).hexdigest()
        # Serialize file creation and removal. Only the per-ID lock spans the turn.
        gate = stack.enter_context(
            closing(sqlite3.connect(self._locks / "gate", check_same_thread=False))
        )
        with gate:
            gate.execute("BEGIN EXCLUSIVE")
            # Recover a lock if its owner exited between retirement and unlink.
            if sys.platform != "win32" and path.exists():
                info = path.lstat()
                if (
                    stat.S_ISREG(info.st_mode)
                    and info.st_nlink == 1
                    and info.st_size == len(_RETIRED)
                    and path.read_bytes() == _RETIRED
                ):
                    path.unlink()
            lock = sqlite3.connect(path, timeout=0, check_same_thread=False)
            try:
                lock.execute("BEGIN EXCLUSIVE")
            except sqlite3.Error as error:
                lock.close()
                if str(error) == "database is locked":
                    raise _busy(key) from error
                raise
            stack.callback(self._release, gate, lock, path)

        try:
            self._path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
        with closing(sqlite3.connect(self._path)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS agents_codex_conversations "
                "(conversation_id TEXT PRIMARY KEY, snapshot TEXT NOT NULL)"
            )
            row = db.execute(
                "SELECT snapshot FROM agents_codex_conversations WHERE conversation_id = ?",
                (key,),
            ).fetchone()
        return StoredConversation(ConversationState.from_json(row[0]) if row else None)

    def _save(self, key: str, state: ConversationState) -> None:
        snapshot = state.to_json()
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute(
                "INSERT INTO agents_codex_conversations (conversation_id, snapshot) VALUES (?, ?) "
                "ON CONFLICT (conversation_id) DO UPDATE SET snapshot = excluded.snapshot",
                (key, snapshot),
            )

    @asynccontextmanager
    async def lock(self, conversation_id: str) -> AsyncIterator[StoredConversation]:
        _validate_id(conversation_id)
        stack = ExitStack()
        try:
            record = await run_sync(lambda: self._load(stack, conversation_id))
            if self.checkpoint_during_turn:
                record = _Checkpoint(record.state, lambda state: self._save(conversation_id, state))
            yield record
            state = record.state
            if state is not None:
                await run_sync(lambda: self._save(conversation_id, state))
        finally:
            await run_sync(stack.close)

    async def import_classic(self, session_id: str, *, agent: "Agent") -> None:
        """Copy a v0 text conversation into v1 under the same database and ID.

        Stop Classic writers first. This imports the default agent_sessions and
        agent_messages tables without changing their rows. Only completed plain
        user/assistant text messages are supported. Tool calls, tool results,
        privileged roles and other content fail before creating a v1 snapshot.
        If the session has AdvancedSQLiteSession branch metadata, the stored
        messages must match the main branch in order. Branches are not imported.
        The caller supplies the current agent; import disables the executor and
        makes no model requests. Continue with agent.session(storage=self,
        session_id=session_id, environment=None). An existing v1 ID is refused.
        """
        from openai_agents.codex.engine import Engine

        _validate_id(session_id)
        async with self.lock(session_id) as record:
            if record.state is not None:
                raise RunError("A v1 session already exists for this ID", code="session_exists")
            messages = await run_sync(lambda: self._classic_messages(session_id))
            async with Engine() as engine:
                await engine._open_session(agent, None, None, save_settings=True)
                state = ConversationState(
                    await engine._request("import_messages", {"messages": messages})
                )
                engine._save_settings(state)
                state["session_id"] = session_id
                record.state = state

    def _classic_messages(self, session_id: str) -> list[dict[str, Any]]:
        with closing(sqlite3.connect(self._path)) as db:
            tables = {
                row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if not {"agent_sessions", "agent_messages"} <= tables:
                raise RunError(
                    "No default Classic session tables", code="classic_session_not_found"
                )
            db.execute("BEGIN")
            if (
                db.execute(
                    "SELECT 1 FROM agent_sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                is None
            ):
                raise RunError("Classic session ID was not found", code="classic_session_not_found")
            rows = db.execute(
                "SELECT id, message_data FROM agent_messages WHERE session_id = ? ORDER BY id",
                (session_id,),
            ).fetchall()
            if rows and "message_structure" in tables:
                _check_classic_branch(db, session_id, rows)
        if not rows:
            raise RunError("Classic session has no messages", code="unsupported_classic_history")
        try:
            return [_classic_message(data) for _, data in rows]
        except (ValueError, TypeError, KeyError, RecursionError):
            # Decoder errors retain the source message. Raise outside the handler.
            pass
        raise RunError(
            "Classic import supports only completed plain user and assistant text "
            "messages. Continue other sessions with openai_agents.classic.",
            code="unsupported_classic_history",
        )

    async def deny_approval(self, session_id: str, turn_id: str, call_id: str) -> None:
        """Deny one pending call without invoking a tool, approver, or model.

        Use the IDs from the `approval_pending` error, even if the tool was
        removed or its revision changed. The next turn sees the refusal.
        A call that may already have run must go through `resolve_tool`.
        """
        from openai_agents.codex._pending_approval import _pending_call
        from openai_agents.codex._recovery import version_for
        from openai_agents.codex.engine import _rejected

        _validate_id(turn_id)
        _validate_id(call_id)
        async with self.lock(session_id) as record:
            state = record.state
            call, _ = _pending_call(state, session_id, turn_id, call_id, dispatch=False)
            assert state is not None
            del call["approval"]
            call["output"] = _rejected()
            state["version"] = version_for(state["sdk_recovery"]["calls"])

    async def resolve_tool(
        self,
        session_id: str,
        turn_id: str,
        call_id: str,
        *,
        output: str,
    ) -> None:
        """Record an app-verified outcome for an uncertain call without running it.

        Check the external system before supplying the model-visible result.
        Both IDs must match a still-unresolved call. This does not retry the
        handler, approve another call, or undo an effect. Use the current tool
        output policies when deciding what text is safe to persist and disclose.
        """
        from openai_agents.codex._recovery import _read

        _validate_id(turn_id)
        _validate_id(call_id)
        if not isinstance(output, str):
            raise TypeError("Reconciliation requires text output")
        async with self.lock(session_id) as record:
            recovery = _read(record.state) if record.state is not None else None
            call = recovery["calls"].get(call_id) if recovery is not None else None
            if (
                recovery is None
                or recovery["turn_id"] != turn_id
                or call is None
                or "output" in call
                or "approval" in call
            ):
                raise RunError("No matching unresolved tool call", code="tool_reconciliation_stale")
            call["output"] = {
                "success": True,
                "contentItems": [{"type": "inputText", "text": output}],
            }


class _Checkpoint(StoredConversation):
    """A private SQLite record that can commit without releasing its session lock."""

    def __init__(
        self, state: ConversationState | None, save: Callable[[ConversationState], None]
    ) -> None:
        super().__init__(state)
        self._save = save

    async def checkpoint(self, state: ConversationState) -> None:
        saved = deepcopy(state)
        committed = False

        def save() -> None:
            nonlocal committed
            self._save(saved)
            committed = True

        try:
            await run_sync(save)
        finally:
            # Cancellation can arrive after SQLite commits but before its await
            # returns. Cleanup must see that commit before saving another state.
            if committed:
                self.state = saved


def _check_classic_branch(
    db: sqlite3.Connection, session_id: str, rows: list[tuple[int, str]]
) -> None:
    # Advanced sessions can use a separate message table in the same database.
    keys = db.execute("PRAGMA foreign_key_list(message_structure)")
    if not any(key[3] == "message_id" and key[2].lower() == "agent_messages" for key in keys):
        return
    if (
        db.execute("SELECT 1 FROM message_structure WHERE session_id = ?", (session_id,)).fetchone()
        is None
    ):
        return

    # Older versions of Classic could leave message rows behind after deleting a branch.
    main = db.execute(
        "SELECT message_id FROM message_structure"
        " WHERE session_id = ? AND branch_id = 'main' ORDER BY sequence_number",
        (session_id,),
    )
    if [message_id for (message_id,) in main] != [message_id for message_id, _ in rows]:
        raise RunError(
            "Stored messages do not match the main branch. "
            "Continue this session with openai_agents.classic.",
            code="unsupported_classic_history",
        )


def _classic_message(data: str) -> dict[str, Any]:
    item = json.loads(data)
    if (
        not isinstance(item, dict)
        or item.get("type", "message") != "message"
        or item.get("role") not in ("user", "assistant")
        or item.get("status", "completed") != "completed"
        or set(item) - {"type", "role", "content", "id", "status"}
    ):
        raise ValueError
    content = item["content"]
    if isinstance(content, str):
        content = [{"type": "input_text", "text": content}]
    if not isinstance(content, list) or not content:
        raise ValueError
    parts = []
    for part in content:
        if (
            not isinstance(part, dict)
            or part.get("type") not in ("input_text", "output_text")
            or not isinstance(part.get("text"), str)
            or set(part) - {"type", "text", "annotations", "logprobs"}
            or part.get("annotations")
            or part.get("logprobs")
        ):
            raise ValueError
        parts.append(
            {
                "type": "output_text" if item["role"] == "assistant" else "input_text",
                "text": part["text"],
            }
        )
    return {"type": "message", "role": item["role"], "content": parts}
