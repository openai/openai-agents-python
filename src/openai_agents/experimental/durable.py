"""Encrypted recovery of direct function approvals on the pinned model-step path."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import dataclass, field, replace
from time import time_ns
from typing import Any, Literal
from uuid import uuid4

from openai_agents.codex._settings import settings_for
from openai_agents.codex._storage_crypto import StorageCipher
from openai_agents.codex._threads import run_sync
from openai_agents.codex.agent import Agent, _AgentToolHandler, _model_steps
from openai_agents.codex.approvals import ApprovalHandler, ApprovalRequest
from openai_agents.codex.engine import codex_version
from openai_agents.codex.errors import RunError
from openai_agents.codex.provider import ModelProvider
from openai_agents.codex.result import RunResult
from openai_agents.codex.sqlite import SQLiteSessionStorage
from openai_agents.codex.tool import FunctionTool, Tool
from openai_agents.version import __version__

from ._tool_context import ToolContext, current_tool_call
from .model_steps import (
    _DECLINED,
    _approval_request,
    _dispatch,
    _Handler,
    _params,
    _Payload,
    _run,
    _settings as _step_settings,
    run_model_step,
)

__all__ = ["PausedAction", "SQLiteModelSteps", "ToolContext", "current_tool_call"]


@dataclass(frozen=True)
class PausedAction:
    """The original call's identity, without its arguments."""

    call: ToolContext = field(repr=False)
    reason: Literal["approval_required", "binding_required", "outcome_unknown"]
    step: int
    version: int = 1


def _conflict() -> RunError:
    return RunError("The workflow or action no longer matches", code="operation_conflict")


def _fingerprint(arguments: object) -> bytes | None:
    # JSON would silently coerce tuples, numeric keys and subclasses. Repeated
    # container references also have different mutation semantics in Python.
    seen: set[int] = set()

    def plain(value: object) -> bool:
        if type(value) in (str, bool, int, float) or value is None:
            return True
        if id(value) in seen:
            return False
        seen.add(id(value))
        if type(value) is list:
            return all(plain(v) for v in value)
        if type(value) is dict:
            return all(type(k) is str and plain(v) for k, v in value.items())
        return False

    try:
        if plain(arguments):
            # Preserve dictionary order because a Python handler can observe it.
            raw = json.dumps(arguments, ensure_ascii=False, allow_nan=False)
            return hashlib.sha256(raw.encode()).digest()
    except (ValueError, RecursionError):
        pass
    return None


class _AncestorDenied(Exception):
    def __init__(self, owner: _Activities) -> None:
        self.owner = owner


class _Pause(Exception):
    def __init__(self, result: PausedAction) -> None:
        self.result = result


@dataclass(frozen=True, kw_only=True)
class _SavedApprovalRequest(ApprovalRequest):
    details: dict[str, Any] = field(repr=False)


class _Inspected(Exception):
    def __init__(self, request: ApprovalRequest) -> None:
        self.request = request


class SQLiteModelSteps:
    """Save direct function calls before review and recover them on another local worker.

    Use the same private, intact database, encryption key, opaque operation ID and
    approval_scope on every worker. The existing encrypt extra is required.
    approval_scope must identify the authenticated account, permissions, policy and
    tool implementation versions. Model credentials remain live and are matched
    by a keyed fingerprint; they are never serialized into the journal.

    Agent.run(..., durable=journal, operation_id=...) opts into this journal.
    Ordinary Agent runs, streaming and native sessions do not gain restartable approvals.

    Import ToolContext and current_tool_call from this module.

    The accessor identifies this adapter's current reviewer or Python callback.
    Matching bindings preserve its saved action identity after a worker restart.

    start returns a PausedAction before protected dispatch. Persist its identity in
    application custody. inspect_approval returns a detached ApprovalRequest for
    that exact action_id and version after checking the current bindings, without
    review or dispatch. Function approval details use the ordinary "tool" key
    for the function name and "arguments" for private saved, validated values,
    including the original resolved defaults. The detached copy is private;
    expose those values only to authenticated reviewers. Stale or unresolved actions fail
    inspection without renewing the action. resume accepts that identity with a
    boolean decision. The current async approval_handler must also approve before
    the real tool runs. A recorded, unstarted approval is rechecked after restart.
    A changed scope, provider or tool definition fails closed. If a target or
    permission can change while the operation is in progress, supply a synchronous,
    side-effect-free action_binding for every protected call and specialist. Return
    a trusted target identity and current authorization revision in one string,
    or None when unknown. Change the revision whenever the relevant policy or
    permissions change, even if the approval_handler is the same callable. The
    SDK cannot detect changes hidden inside a callback. The application must
    enforce the bound target and authorization through execution.

    Decorated function tools provide synchronous trusted rewrites, defaults and validation.
    Validators and rewrites must have no side effects. Defaults are resolved once
    and saved with the original action. Replay validates those saved values instead
    of generating defaults again. Changed rewrites or validation cannot replace the
    authorized values. Prepared arguments must be plain JSON data. Output transforms,
    policy timeouts, deferred tools, native tools and program calls are unsupported.
    Acyclic SDK Agent.as_tool returning specialist chains are recoverable without
    executors or custom output extractors. Their frames share this encrypted journal;
    arbitrary nested runs and cyclic agent graphs remain unsupported.
    max_steps defaults to ten model generations shared by the root and all descendants.

    Set max_steps=None for an uncapped operation. Rebind the same limit on recovery.

    Replaying recorded model replies or tool receipts does not spend another step.

    Dispatch is committed before the callback. Missing receipts return
    outcome_unknown and never rerun the callback. Only trusted callers may supply
    a destination-verified, model-safe receipt, or attest confirmed_not_sent when
    no previous worker can still send it. That attestation requires fresh approval.
    Never restore an older journal or reuse an operation ID. This journal does not
    implement conversation forks or remembered grants; each action is separate.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        encryption_key: str | bytes,
        approval_scope: str,
        provider: ModelProvider | None = None,
        action_binding: Callable[[ApprovalRequest], str | None] | None = None,
        approval_ttl_seconds: int | None = None,
        max_steps: int | None = 10,
    ) -> None:
        if not isinstance(approval_scope, str) or not approval_scope.strip():
            raise ValueError("Supply the trusted account and version in approval_scope")
        if max_steps is not None and (type(max_steps) is not int or max_steps < 1):
            raise ValueError("max_steps must be a positive integer or None")
        if approval_ttl_seconds is not None and (
            type(approval_ttl_seconds) is not int or approval_ttl_seconds < 1
        ):
            raise ValueError("approval_ttl_seconds must be a positive integer")
        if action_binding is not None and (
            not callable(action_binding) or inspect.iscoroutinefunction(action_binding)
        ):
            raise TypeError("action_binding must be synchronous")
        if provider is not None and type(provider) is not ModelProvider:
            raise TypeError("Expected ModelProvider")
        self._cipher = StorageCipher(encryption_key)
        self._scope, self._provider = approval_scope, provider
        self._action_binding, self._approval_ttl_seconds = action_binding, approval_ttl_seconds
        self._max_steps = max_steps
        self._store = SQLiteSessionStorage(path)

    async def start(
        self, agent: Agent, prompt: str, *, operation_id: str
    ) -> RunResult | PausedAction:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Expected a nonempty prompt")
        return await self._drive(_Activities(self, agent, operation_id), prompt)

    async def resume(
        self,
        agent: Agent,
        *,
        operation_id: str,
        action_id: str | None = None,
        version: int = 1,
        approve: bool | None = None,
        receipt: str | None = None,
        confirmed_not_sent: bool = False,
        expected_prompt: str | None = None,
    ) -> RunResult | PausedAction:
        """Rebind current policy to the original action; never infer non-dispatch from a timeout."""
        if (
            type(version) is not int
            or version < 1
            or (action_id is None and version != 1)
            or type(confirmed_not_sent) is not bool
            or (approve is not None and type(approve) is not bool)
            or (receipt is not None and not isinstance(receipt, str))
            or sum((approve is not None, receipt is not None, confirmed_not_sent))
            != int(action_id is not None)
        ):
            raise ValueError("Pair an action_id and version with exactly one decision")
        return await self._drive(
            _Activities(
                self,
                agent,
                operation_id,
                action_id=action_id,
                version=version,
                approve=approve,
                receipt=receipt,
                confirmed_not_sent=confirmed_not_sent,
            ),
            None,
            expected_prompt,
        )

    async def inspect_approval(
        self,
        agent: Agent,
        *,
        operation_id: str,
        action_id: str,
        version: int,
    ) -> ApprovalRequest:
        """Read the saved proposal without approving, reviewing or executing it.

        Use the same trusted scope, provider and bindings as start/resume. The
        application must authenticate and authorize the reader before calling.
        Only a matching pending protected action can be inspected. A stale
        identity or binding raises operation_conflict without changing the action.
        Returned details are a private, detached copy; repr omits those details.
        """
        if (
            not isinstance(action_id, str)
            or not action_id
            or type(version) is not int
            or version < 1
        ):
            raise ValueError("Expected an action_id and positive approval version")
        journal = _Activities(
            self, agent, operation_id, action_id=action_id, version=version, inspect_only=True
        )
        try:
            await self._drive(journal, None)
        except _Inspected as inspected:
            return inspected.request
        raise _conflict()

    async def _drive(
        self, journal: _Activities, prompt: str | None, expected_prompt: str | None = None
    ) -> RunResult | PausedAction:
        async with self._store.lock("durable-key"):
            await run_sync(journal.authenticate)
        async with self._store.lock(journal.key):
            await run_sync(journal.load)
            if prompt is None:
                if not journal.saved:
                    raise RunError("Workflow not found", code="operation_not_found")
                prompt = journal.saved[0].get("prompt")
                if not isinstance(prompt, str):
                    raise _conflict()
                if expected_prompt is not None and prompt != expected_prompt:
                    raise _conflict()
            elif journal.saved:
                raise RunError("Operation already started. Use resume.", code="operation_used")
            try:
                return await journal.execute(prompt)
            except _Pause as pause:
                return pause.result


class _ActionJournal:
    """One encrypted journal service for root actions and embedded child frames."""

    def __init__(
        self,
        cipher: StorageCipher,
        path: os.PathLike[str],
        key: str,
        *,
        inspect_only: bool,
        frame: _Payload | None,
        commit: Callable[[], Awaitable[None]] | None,
    ) -> None:
        self.cipher, self.path, self.key = cipher, path, key
        self.inspect_only, self._frame, self._commit = inspect_only, frame, commit
        self.saved: list[_Payload] = []
        self.position = -1

    def authenticate(self) -> None:
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS agents_model_step_key (token TEXT NOT NULL)")
                mode = db.execute("SELECT token FROM agents_model_step_key").fetchone()
                if mode is None:
                    if self.inspect_only:
                        raise _conflict()
                    legacy = db.execute(
                        "SELECT 1 FROM sqlite_master "
                        "WHERE type='table' AND name='agents_model_steps'"
                    ).fetchone()
                    if legacy and db.execute("SELECT 1 FROM agents_model_steps LIMIT 1").fetchone():
                        # A different key would give existing operations different IDs.
                        # Never establish a new key over receipts we cannot authenticate.
                        raise _conflict()
                    db.execute(
                        "INSERT INTO agents_model_step_key VALUES (?)",
                        (self.cipher.seal("agents.model.steps.v1", "mode"),),
                    )
                elif self.cipher.open(mode[0], "mode") != "agents.model.steps.v1":
                    raise _conflict()

    def load(self) -> None:
        if self._frame is not None:
            self.saved = json.loads(json.dumps(self._frame["records"]))
            return
        head = None
        last_payload = None
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS agents_model_steps ("
                "operation TEXT, position INTEGER, payload TEXT NOT NULL, "
                "PRIMARY KEY (operation, position))"
            )
            for position, payload in db.execute(
                "SELECT position, payload FROM agents_model_steps "
                "WHERE operation=? ORDER BY position",
                (self.key,),
            ):
                if position == -1:
                    head = payload
                    continue
                if position != len(self.saved):
                    raise _conflict()
                self.saved.append(json.loads(self.cipher.open(payload, f"{self.key}:{position}")))
                last_payload = payload
        if head != (self.cipher.digest(last_payload.encode()) if last_payload else None):
            raise _conflict()

    async def save(self, event: _Payload) -> None:
        if self._frame is not None:
            records = self._frame["records"]
            snapshot = json.loads(json.dumps(event, allow_nan=False))
            if self.position == len(records):
                records.append(snapshot)
            else:
                records[self.position] = snapshot
            assert self._commit is not None
            await self._commit()
            return

        def write() -> None:
            payload = self.cipher.seal(
                json.dumps(event, allow_nan=False), f"{self.key}:{self.position}"
            )
            with closing(sqlite3.connect(self.path)) as db, db:
                # Commit the last record's fingerprint with it. A missing tail must
                # never turn a dispatched callback into a new one.
                db.executemany(
                    "INSERT INTO agents_model_steps VALUES (?,?,?) "
                    "ON CONFLICT(operation,position) DO UPDATE SET payload=excluded.payload",
                    [
                        (self.key, self.position, payload),
                        (self.key, -1, self.cipher.digest(payload.encode())),
                    ],
                )

        await run_sync(write)

    def advance(self, identity: str) -> _Payload | None:
        self.position += 1
        if self.position < len(self.saved):
            event = self.saved[self.position]
            if event["id"] != identity:
                raise _conflict()
            return event
        return None

    async def dispatch_action(
        self,
        activities: _Activities,
        call: ToolContext,
        arguments: _Payload,
        reviewer: ApprovalHandler | None,
        handler: _Handler,
    ) -> Any:
        identity = activities.cipher.digest(f"{activities.key}:{call.action_id}".encode())
        previous = activities.advance(identity)
        event: _Payload = (
            previous
            if previous is not None
            else {"id": identity, "action_id": uuid4().hex, "status": "new"}
        )
        call = replace(call, operation_id=activities.operation_id, action_id=event["action_id"])
        status = event["status"]
        specialist = activities.specialists.get(call.tool_name)
        version = event.get("version", 1)

        async def record(status: str, output: str | None = None) -> None:
            event.update(status=status, output=output)
            await activities.save(event)

        async def renew() -> None:
            event["version"] = version + 1
            event.pop("approved_at", None)
            await record("requested")
            raise _Pause(PausedAction(call, "approval_required", activities.steps, version + 1))

        async def check_expiry() -> None:
            if activities.approval_ttl_seconds is None:
                return
            granted = event.get("approved_at")
            if type(granted) is not int or not (
                0 <= time_ns() - granted < activities.approval_ttl_seconds * 1_000_000_000
            ):
                if activities.inspect_only:
                    raise _conflict()
                await renew()

        activities._check_live()
        if status == "returned":
            return event["output"]
        if status == "declined":
            return _DECLINED
        if activities.position < len(activities.saved) - 1:
            raise _conflict()
        if status == "dispatched":
            if activities.action_id == call.action_id and activities.confirmed_not_sent:
                if reviewer is None:
                    raise _conflict()
                await renew()
            if activities.action_id != call.action_id or activities.receipt is None:
                raise _Pause(PausedAction(call, "outcome_unknown", activities.steps, version))
            await record("returned", activities.receipt)
            return activities.receipt
        if status not in ("new", "requested", "approved", "unbound"):
            raise _conflict()
        if (
            reviewer is not None
            and activities.action_id == call.action_id
            and activities.approve is False
        ):
            await record("declined")
            return _DECLINED

        original_arguments = json.loads(json.dumps(arguments, allow_nan=False))
        tool = activities.decorated.get(call.tool_name)

        def prepare_arguments() -> tuple[_Payload, bytes]:
            if tool is None:
                raise _conflict()
            supplied: _Payload | None = None
            try:
                raw = json.loads(json.dumps(original_arguments, allow_nan=False))
                rewritten = tool.input_transform(raw) if tool.input_transform is not None else raw
                if inspect.iscoroutine(rewritten):
                    rewritten.close()
                elif isinstance(rewritten, dict):
                    supplied = rewritten
            except Exception:
                pass
            if supplied is None:
                raise RunError(
                    "Expected valid JSON arguments after preparation", code="invalid_step"
                )
            saved = event.get("arguments")
            if saved is None:
                if status != "new":
                    # An older record without the resolved values cannot reconstruct
                    # the original action by generating another default.
                    raise _conflict()
                candidate = supplied
            else:
                if not isinstance(saved, dict):
                    raise _conflict()
                fields = event.get("prepared_fields")
                if fields is None and tool.input_transform is None:
                    fields = list(original_arguments)
                if not isinstance(fields, list) or set(fields) != supplied.keys():
                    raise _conflict()
                # Preserve omitted defaults while rechecking the current rewrite
                # of each supplied field. Never let removed fields reuse a grant.
                candidate = {**json.loads(json.dumps(saved)), **supplied}
            prepared: _Payload | None = None
            digest = None
            try:
                if specialist is not None:
                    if (
                        set(candidate) != {"input"}
                        or not isinstance(candidate["input"], str)
                        or not candidate["input"].strip()
                    ):
                        raise _conflict()
                    prepared = candidate
                else:
                    prepared = tool._prepare_review(candidate)
                digest = _fingerprint(prepared)
            except Exception:
                pass
            if prepared is None or digest is None:
                raise RunError(
                    "Expected valid JSON arguments after preparation", code="invalid_step"
                )
            if saved is not None and digest != _fingerprint(saved):
                raise _conflict()
            if saved is None:
                event.update(
                    arguments=json.loads(json.dumps(prepared, allow_nan=False)),
                    prepared_fields=list(supplied),
                )
            return prepared, digest

        arguments, digest = prepare_arguments()
        prepared_id = activities.cipher.digest(digest)

        async def check_binding() -> None:
            target: str | None = prepared_id
            if activities.action_binding is not None:
                try:
                    request = _approval_request(call, arguments)
                    bound = activities.action_binding(request)
                    target = (
                        activities.cipher.digest(json.dumps([prepared_id, bound]).encode())
                        if isinstance(bound, str) and bound.strip()
                        else None
                    )
                except Exception:
                    target = None
            if specialist is not None and reviewer is None:
                if target is None or (
                    (status != "new" or "child" in event) and target != event.get("target")
                ):
                    raise _conflict()
                event["target"] = target
                return
            if target is not None and target == event.get("target"):
                return
            if "child" in event:
                raise _conflict()
            if activities.inspect_only:
                raise _conflict()
            if status != "unbound" or target is not None:
                event.update(action_id=uuid4().hex, target=target, version=1)
                event.pop("approved_at", None)
                await record("unbound" if target is None else "requested")
            raise _Pause(
                PausedAction(
                    replace(call, action_id=event["action_id"]),
                    "binding_required" if target is None else "approval_required",
                    activities.steps,
                )
            )

        if specialist is not None and reviewer is None:
            await check_binding()
        if reviewer is not None:
            await check_binding()
            if activities.inspect_only and "child" not in event:
                if (
                    status not in ("requested", "approved")
                    or call.action_id != activities.action_id
                ):
                    raise _conflict()
                request = _approval_request(call, arguments)
                raise _Inspected(
                    _SavedApprovalRequest(
                        kind=request.kind,
                        thread_id=request.thread_id,
                        turn_id=request.turn_id,
                        call_id=request.call_id,
                        details=request.details,
                    )
                )
            if status == "new":
                await record("requested")
            if status != "approved" and activities.action_id == call.action_id:
                if activities.approval_ttl_seconds is not None:
                    event["approved_at"] = time_ns()
                await record("approved")
            elif status != "approved":
                raise _Pause(PausedAction(call, "approval_required", activities.steps, version))
            await check_expiry()

        if activities.inspect_only and specialist is None:
            raise _conflict()

        async def invoke(prepared: _Payload) -> Any:
            # Revalidate the original values after review, without regenerating
            # defaults or replacing the payload covered by the pending decision.
            prepare_arguments()
            if reviewer is not None:
                await check_expiry()
            if specialist is None:
                await record("dispatched")
            activities._check_live()
            if activities._authorize_parent is not None:
                await activities._authorize_parent(True)
                activities._check_live()
            # A journal write or ancestor review may suspend after this action's review.
            if reviewer is not None and activities.agent.approval_handler is not reviewer:
                raise _conflict()
            prepare_arguments()
            if reviewer is not None or specialist is not None:
                # Check immediately before the callback, after review and disk I/O.
                await check_binding()
                if reviewer is not None:
                    await check_expiry()
            if specialist is not None:

                async def authorize_parent(review: bool) -> None:
                    current_reviewer = (
                        activities.agent.approval_handler if reviewer is not None else None
                    )

                    async def checked(_arguments: _Payload) -> None:
                        prepare_arguments()
                        activities._check_live()
                        await check_binding()
                        if reviewer is not None:
                            await check_expiry()
                        # Check older ancestors after this review has finished awaiting.
                        if activities._authorize_parent is not None:
                            await activities._authorize_parent(review)
                        activities._check_live()
                        prepare_arguments()
                        await check_binding()
                        if reviewer is not None:
                            await check_expiry()
                            if activities.agent.approval_handler is not current_reviewer:
                                raise _conflict()

                    if not review or activities.inspect_only:
                        await checked(arguments)
                    else:
                        activities._check_live()
                        if reviewer is not None and current_reviewer is None:
                            raise _conflict()
                        if await _dispatch(call, arguments, current_reviewer, checked) is _DECLINED:
                            raise _AncestorDenied(activities)

                return await activities._returning_child(
                    event, call, prepared, specialist, authorize_parent
                )
            return await handler(prepared)

        async def settle() -> Any:
            try:
                output = await _dispatch(call, arguments, reviewer, invoke)
            except _AncestorDenied as denied:
                if denied.owner is not activities:
                    if specialist is None:
                        # Intent was saved, but ancestor denial proves no handler was invoked.
                        await record("approved" if reviewer is not None else status)
                    raise
                output = _DECLINED
            if output is _DECLINED:
                await record("declined")
            elif isinstance(output, str):
                await record("returned", output)
            return output

        if specialist is not None:
            if activities.inspect_only:
                return await invoke(arguments)
            return await settle()

        # Keep a late tool receipt under this lock, even if its handler catches
        # cancellation. The caller must still stop before the next action.
        return (await asyncio.gather(settle()))[0]


class _Activities(_ActionJournal):
    def __init__(
        self,
        host: SQLiteModelSteps,
        agent: Agent,
        operation_id: str,
        *,
        action_id: str | None = None,
        version: int = 1,
        approve: bool | None = None,
        receipt: str | None = None,
        confirmed_not_sent: bool = False,
        inspect_only: bool = False,
        parent: _Activities | None = None,
        frame: _Payload | None = None,
        commit: Callable[[], Awaitable[None]] | None = None,
        authorize_parent: Callable[[bool], Awaitable[None]] | None = None,
    ) -> None:
        if not isinstance(operation_id, str) or not operation_id.strip():
            raise ValueError("Expected a nonempty operation_id")
        if parent is None and _model_steps.get() is not None:
            raise RunError("Cannot nest durable workflows", code="unsupported_step")
        self.parent = parent
        self._root: _Activities = self if parent is None else parent._root
        self._authorize_parent = authorize_parent
        self.host, self.agent, self.operation_id = host, agent, operation_id
        self.scope, self.action_binding = host._scope, host._action_binding
        self.approval_ttl_seconds = host._approval_ttl_seconds
        self.action_id, self.version, self.approve = action_id, version, approve
        self.receipt, self.confirmed_not_sent = receipt, confirmed_not_sent
        super().__init__(
            host._cipher,
            host._store._path,
            "workflow:" + host._cipher.digest(operation_id.encode()),
            inspect_only=inspect_only,
            frame=frame,
            commit=commit,
        )
        self.decorated: dict[str, FunctionTool] = {}
        self.specialists: dict[str, _AgentToolHandler] = {}
        self.started = False
        if parent is None:
            self._steps = 0

    @property
    def steps(self) -> int:
        return self._root._steps

    def load(self) -> None:
        super().load()
        if self.parent is None:
            # Include settled child frames even when replay can reuse their outputs.
            frames = [self.saved]
            self._steps = 0
            while frames:
                for event in frames.pop():
                    self._steps += int("action_id" not in event)
                    if "child" in event:
                        frames.append(event["child"]["records"])

    async def execute(self, prompt: str) -> RunResult:
        token = _model_steps.set(self.run)
        try:
            return await self.agent.run(prompt, environment=None)
        finally:
            _model_steps.reset(token)

    def _tools(
        self, agent: Agent
    ) -> tuple[list[Tool], dict[str, FunctionTool], dict[str, _AgentToolHandler]]:
        tools: list[Tool] = []
        decorated: dict[str, FunctionTool] = {}
        specialists: dict[str, _AgentToolHandler] = {}
        for tool in agent.tools:
            edge = tool.handler if type(tool) is FunctionTool else None
            specialist = type(edge) is _AgentToolHandler
            if (
                type(tool) is not FunctionTool
                or (not specialist and tool._decorated_handler() is None)
                or tool.output_transform is not None
                or tool.policy_timeout is not None
                or tool.defer_loading
            ):
                raise RunError(
                    "Durable steps require decorated functions or SDK returning specialists",
                    code="unsupported_step",
                )
            if specialist:
                assert isinstance(edge, _AgentToolHandler)
                if (
                    not edge.recoverable
                    or type(edge.agent) is not Agent
                    or tool.input_transform is not None
                ):
                    raise RunError(
                        "Recovery supports SDK returning specialists "
                        "without an executor or extractor",
                        code="unsupported_step",
                    )
                specialists[tool.name] = edge

                async def returning(_arguments: _Payload) -> str:
                    # The journal resumes the recorded child, never this wrapper.
                    raise _conflict()

                tools.append(replace(tool, handler=returning))
            else:
                if tool.input_transform is not None and (
                    not inspect.isfunction(tool.input_transform)
                    or inspect.iscoroutinefunction(tool.input_transform)
                ):
                    raise RunError("Unsupported argument rewrite", code="unsupported_step")
                tools.append(
                    replace(
                        tool,
                        input_transform=None,
                        handler=tool._handler_for_call(None, prepared=True),
                    )
                )
            decorated[tool.name] = replace(tool)
        # Validate policy and the model-step surface before any generation or callback.
        try:
            settings, _ = _step_settings(
                replace(agent, tools=tools), approval_scope=self.scope, dispatch=self.dispatch
            )
            _params(settings)
        except (TypeError, ValueError) as error:
            raise RunError(str(error), code="invalid_step") from error
        return tools, decorated, specialists

    def _configuration(self, agent: Agent, *, ancestors: frozenset[int] = frozenset()) -> _Payload:
        if id(agent) in ancestors:
            raise RunError("Cyclic returning specialists are unsupported", code="unsupported_step")
        _, _, specialists = self._tools(agent)
        settings = settings_for(agent, None, provider_required=True)
        if specialists:
            children = {}
            for name, edge in specialists.items():
                assert edge.agent is not None
                children[name] = self._configuration(edge.agent, ancestors=ancestors | {id(agent)})
            settings["returning_specialists"] = children
        return settings

    def _binding(self, agent: Agent) -> list[Any]:
        settings = self._configuration(agent)
        route = self.host._provider or ModelProvider(
            base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
            api_key=os.environ.get("OPENAI_API_KEY", ""),
        )
        return [
            1,
            __version__,
            codex_version(),
            self.scope,
            self.cipher.digest(
                json.dumps(
                    settings,
                    sort_keys=True,
                    allow_nan=False,
                ).encode()
            ),
            self.cipher.digest(json.dumps([route.base_url, route.api_key]).encode()),
            self.action_binding is not None,
            self.approval_ttl_seconds,
            self.host._max_steps,
        ]

    def _check_live(self) -> None:
        if self.parent is not None:
            self.parent._check_live()
        if self._binding(self.agent) != self.binding:
            raise _conflict()

    def _check_step_limit(self) -> None:
        if self.host._max_steps is not None and self.steps >= self.host._max_steps:
            raise RunError("Model step limit reached", code="step_limit_exceeded")

    async def run(self, agent: Agent, prompt: str) -> RunResult:
        if self.started:
            raise RunError("Cannot nest durable workflows", code="unsupported_step")
        self.started = True
        tools, self.decorated, self.specialists = self._tools(agent)
        self.binding = self._binding(agent)
        self.provider = self.host._provider or ModelProvider(
            base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
            api_key=os.environ.get("OPENAI_API_KEY", ""),
        )
        if self._frame is not None and self._frame["binding"] != self.binding:
            raise _conflict()
        if self.saved and self.saved[0]["binding"] != self.binding:
            raise _conflict()
        if self.action_id is not None:
            # Check the target before replay can call any ancestor's reviewer.
            last = self.saved[-1]
            while last.get("action_id") != self.action_id:
                child = last.get("child")
                if not child or not child["records"] or last.get("status") == "declined":
                    raise _conflict()
                if "output" in child:
                    # A completed specialist may already have exhausted the shared budget.
                    if last.get("status") == "returned" and not self.inspect_only:
                        self._check_step_limit()
                    raise _conflict()
                last = child["records"][-1]
            allowed = (
                {"dispatched"}
                if self.receipt is not None or self.confirmed_not_sent
                else {"requested", "approved"}
            )
            if self.approve is False:
                allowed.add("unbound")
            if last.get("version", 1) != self.version or last.get("status") not in allowed:
                raise _conflict()
        return await _run(
            self.generate,
            replace(agent, tools=tools),
            prompt,
            approval_scope=self.scope,
            dispatch=self.dispatch,
        )

    async def generate(self, request: _Payload) -> _Payload:
        identity = self.cipher.digest(json.dumps(request, sort_keys=True, allow_nan=False).encode())
        self._check_live()
        previous = self.advance(identity)
        if previous is not None:
            if "reply" not in previous:
                raise RunError("Model outcome is unknown", code="operation_unresolved")
            reply = previous["reply"]
            if not isinstance(reply, dict):
                raise _conflict()
            return reply
        if self.inspect_only:
            raise _conflict()
        self._check_step_limit()
        self._root._steps += 1
        event: _Payload = {"id": identity}
        if self.position == 0:
            event.update(prompt=request["input"]["text"], binding=self.binding)
        await self.save(event)
        reply = await run_model_step(request, provider=self.provider)
        await self.save({**event, "reply": reply})
        return reply

    async def dispatch(
        self,
        call: ToolContext,
        arguments: _Payload,
        reviewer: ApprovalHandler | None,
        handler: _Handler,
    ) -> Any:
        return await super().dispatch_action(self, call, arguments, reviewer, handler)

    async def _returning_child(
        self,
        event: _Payload,
        call: ToolContext,
        arguments: _Payload,
        edge: _AgentToolHandler,
        authorize_parent: Callable[[bool], Awaitable[None]],
    ) -> str:
        assert edge.agent is not None
        frame = event.get("child")
        if frame is None:
            if self.inspect_only:
                raise _conflict()
            frame = event["child"] = {
                "return_action": call.action_id,
                "prompt": arguments["input"],
                "records": [],
            }
        if frame["return_action"] != call.action_id or frame["prompt"] != arguments["input"]:
            raise _conflict()

        async def commit() -> None:
            await self.save(event)

        child = _Activities(
            self.host,
            edge.agent,
            self.operation_id,
            action_id=None if self.action_id == call.action_id else self.action_id,
            version=self.version,
            approve=self.approve,
            receipt=self.receipt,
            confirmed_not_sent=self.confirmed_not_sent,
            inspect_only=self.inspect_only,
            parent=self,
            frame=frame,
            commit=commit,
            authorize_parent=authorize_parent,
        )
        binding = child._binding(edge.agent)
        if "binding" not in frame:
            frame["binding"] = binding
            # Commit the child identity and return point before the first child request.
            await commit()
        if frame["binding"] != binding:
            raise _conflict()
        # Preparation/replayed receipts validate bindings without executing approval policy.
        await authorize_parent(False)
        if "output" in frame:
            output = frame["output"]
            if self.inspect_only or self.action_id is not None or not isinstance(output, str):
                raise _conflict()
            return output
        child.load()
        result = await child.run(edge.agent, frame["prompt"])
        if result.final_output is None:
            raise RunError("Specialist completed without final text", code="invalid_step")
        frame["output"] = result.final_output
        await commit()
        return result.final_output
