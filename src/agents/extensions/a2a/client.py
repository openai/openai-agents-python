"""Explicit calls to an application-approved A2A 1.0 JSON-RPC endpoint."""

from __future__ import annotations

import json
import math
import re
from collections.abc import AsyncIterator, Awaitable, Sequence
from contextlib import asynccontextmanager, nullcontext, suppress
from typing import Any, Literal, TypeVar
from uuid import uuid4

import anyio
import httpx2
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentSkill,
    CancelTaskRequest,
    GetTaskRequest,
    Message,
    Part,
    Role,
    SecurityRequirement,
    SendMessageConfiguration,
    SendMessageRequest,
    Task,
    TaskState,
)
from google.protobuf import struct_pb2
from google.protobuf.json_format import MessageToDict, ParseDict
from google.protobuf.message import Message as Protobuf

from ...exceptions import AgentsException

_T = TypeVar("_T")
_REQUEST_LIMIT = 64 * 1024
_REQUEST_TOO_LARGE = "A2A request exceeds 64 KiB"
_EMPTY_CONTENT = "Expected nonempty message content"
_RESPONSE_LIMIT = 1024 * 1024


_Reason = Literal["request", "authorization", "timeout", "transport", "protocol", "remote"]


class _Failure(Exception):
    """Only internal checks can supply an error description."""

    def __init__(self, reason: _Reason, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class A2AError(AgentsException):
    """An exchange failed. An unknown outcome means a mutation may have taken effect."""

    def __init__(self, message: str, *, reason: _Reason, outcome_unknown: bool) -> None:
        super().__init__(message)
        self.reason = reason
        self.outcome_unknown = outcome_unknown


def _origin(value: str) -> tuple[str, str, int | None]:
    url = httpx2.URL(value)
    if (
        not url.host
        or url.userinfo
        or url.query
        or url.fragment
        or not (
            url.scheme == "https" or (url.scheme == "http" and url.host in {"127.0.0.1", "::1"})
        )
    ):
        raise ValueError("Use HTTPS or HTTP loopback without credentials, query or fragment")
    return url.scheme, url.host, url.port


def _check_request_size(size: int) -> None:
    if size > _REQUEST_LIMIT:
        raise A2AError(_REQUEST_TOO_LARGE, reason="request", outcome_unknown=False)


def _charge(remaining: int, cost: int) -> int:
    if cost > remaining:
        raise _Failure("request", _REQUEST_TOO_LARGE)
    return remaining - cost


def _blank(value: str) -> bool:
    return not value or value.isspace()


def _identifier(value: str) -> str:
    if _blank(value):
        del value  # A Task can supply a newly decoded string to refresh_task.
        raise ValueError("Expected a nonempty identifier")
    return value


def _copy_part_fields(source: Protobuf, target: Any, remaining: int) -> int:
    # Copy only visible fields. Binary protobuf size can exceed JSON size or include unknown fields.
    target.SetInParent()
    # Reading an empty container can allocate storage on the caller's Python protobuf object.
    if isinstance(source, (struct_pb2.Struct, struct_pb2.ListValue)) and not source.ListFields():
        return remaining
    if isinstance(source, struct_pb2.Struct):
        remaining = _charge(remaining, 2 * len(source.fields))  # Quotes around each key.
        # A map lookup can encode the entire key. Check its length first.
        for key in source.fields:
            remaining = _charge(remaining, len(key))
            remaining = _copy_part_fields(source.fields[key], target.fields[key], remaining)
    elif isinstance(source, struct_pb2.ListValue):
        remaining = _charge(remaining, 2 * len(source.values))  # Even an empty string needs quotes.
        for child in source.values:
            remaining = _copy_part_fields(child, target.values.add(), remaining)
    else:
        # Value contains at most one field. On a Part, read large fields one at a time.
        fields = (
            source.ListFields()
            if isinstance(source, struct_pb2.Value)
            else (
                (field, getattr(source, field.name))
                for field in source.DESCRIPTOR.fields
                if not field.has_presence or source.HasField(field.name)
            )
        )
        for field, value in fields:
            if isinstance(value, Protobuf):
                remaining = _copy_part_fields(value, getattr(target, field.name), remaining)
            else:
                if isinstance(value, (str, bytes)):
                    remaining = _charge(remaining, len(value))
                setattr(target, field.name, value)
    return remaining


def _prepare_request(
    message: Message,
    content: str | Sequence[Part],
    accepted_output_modes: Sequence[str],
    remaining: int,
    return_immediately: bool,
) -> SendMessageRequest:
    modes: list[str] = []
    try:
        if isinstance(content, str):
            remaining = _charge(remaining, 4 + len(content))
            message.parts.add(text=content)
        else:
            nonempty = False
            oversized_blank = 0
            for index, part in enumerate(content, 1):
                try:
                    kind = part.WhichOneof("content")
                    if kind is None:
                        raise ValueError(_EMPTY_CONTENT)
                    # Charge the yielded parts, since a sequence can change size during iteration.
                    if kind == "text" and not nonempty:
                        text = part.text
                        nonempty = not _blank(text)
                        size = len(text)
                        del text
                        # Reject oversized text before the copier decodes the field again.
                        _charge(remaining, 4 + size)
                    else:
                        nonempty = True
                    remaining = _charge(remaining, 4)  # Braces and a quoted field name.
                    remaining = _copy_part_fields(part, message.parts.add(), remaining)
                except _Failure:
                    if nonempty:
                        raise
                    oversized_blank = index
                    break
                finally:
                    # A saved error could otherwise retain a part from a lazy sequence.
                    del part
            if not nonempty:
                # Preserve the blank-message error without consuming more oversized input.
                if oversized_blank and oversized_blank != len(content):
                    raise _Failure("request", _REQUEST_TOO_LARGE)
                raise ValueError(_EMPTY_CONTENT)
        if isinstance(accepted_output_modes, str):
            raise ValueError("Supply a sequence of output media types")
        for mode in accepted_output_modes:
            remaining = _charge(remaining, len(mode) + 2)
            modes.append(mode)
            del mode  # A later iteration can raise or cancel.
        return SendMessageRequest(
            message=message,
            configuration=SendMessageConfiguration(
                accepted_output_modes=modes,
                history_length=0,
                return_immediately=return_immediately,
            ),
        )
    finally:
        # Saving a validation error or cancellation must not retain a partially copied tree.
        del message, modes


def _validate_parts(parts: Sequence[Part]) -> None:
    if any(part.WhichOneof("content") is None for part in parts) or all(
        part.HasField("text") and not part.text.strip() for part in parts
    ):
        raise ValueError(_EMPTY_CONTENT)


def _request(
    content: str | Sequence[Part],
    message_id: str | None,
    context_id: str | None,
    return_immediately: bool,
    accepted_output_modes: Sequence[str],
    *,
    task_id: str | None = None,
) -> SendMessageRequest:
    if isinstance(content, str):
        if _blank(content):
            raise ValueError(_EMPTY_CONTENT)
        _check_request_size(len(content))
    message_id = uuid4().hex if message_id is None else _identifier(message_id)
    if context_id is not None:
        _identifier(context_id)
    size = len(message_id) + len(context_id or "") + len(task_id or "")
    _check_request_size(size)
    try:
        return _prepare_request(
            Message(
                message_id=message_id,
                context_id=context_id,
                task_id=task_id,
                role=Role.ROLE_USER,
            ),
            content,
            accepted_output_modes,
            _REQUEST_LIMIT - size,
            return_immediately,
        )
    except _Failure:
        # Leave the handler before raising so saved errors release temporary parts and strings.
        pass
    raise A2AError(_REQUEST_TOO_LARGE, reason="request", outcome_unknown=False)


@asynccontextmanager
async def _closing(
    resource: httpx2.AsyncClient | httpx2.Response, seconds: float
) -> AsyncIterator[None]:
    try:
        yield
    except BaseException:
        # Give interrupted cleanup a bounded chance without replacing the primary failure.
        with anyio.move_on_after(min(seconds, 1.0), shield=True), suppress(Exception):
            await resource.aclose()
        raise
    else:
        await resource.aclose()


def _encode_rpc(method: str, request: Protobuf) -> tuple[str, bytes]:
    rpc_id = uuid4().hex
    body = json.dumps(
        {"jsonrpc": "2.0", "method": method, "id": rpc_id, "params": MessageToDict(request)},
        ensure_ascii=False,
    ).encode()
    if len(body) > _REQUEST_LIMIT:
        raise _Failure("request", _REQUEST_TOO_LARGE)
    return rpc_id, body


class _Operation:
    """Keep delivery uncertainty local to one public call, including its preflight reads."""

    def __init__(self, client: A2AClient) -> None:
        self.client = client
        self.outcome_unknown = False

    def _check_deadline(self) -> None:
        if anyio.current_time() >= self.deadline:
            raise TimeoutError

    async def _fetch(
        self,
        url: str,
        *,
        mutating: bool = False,
        body: bytes | None = None,
        client: httpx2.AsyncClient | None = None,
    ) -> dict[str, Any]:
        seconds = self.client._timeout
        http = client if client is not None else httpx2.AsyncClient(trust_env=False)
        async with _closing(http, seconds) if client is None else nullcontext():
            headers = {"Accept-Encoding": "identity", "A2A-Version": "1.0"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            request = http.build_request(
                "GET" if body is None else "POST",
                url,
                headers=headers,
                content=body,
                timeout=seconds,
            )
            # Synchronous protobuf processing can outlast the deadline before its timer runs.
            await anyio.lowlevel.checkpoint()
            self._check_deadline()
            if body is not None:
                self.outcome_unknown = mutating
            response = await http.send(request, stream=True, follow_redirects=False)
            async with _closing(response, seconds):
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError
                data = bytearray()
                # Iterate the identity stream directly so the enclosing scope owns cleanup.
                if not isinstance(response.stream, httpx2.AsyncByteStream):
                    raise ValueError
                # Authentication may already have read and cached a one-shot response.
                stream = response.aiter_bytes() if response.is_stream_consumed else response.stream
                async for chunk in stream:
                    if len(data) + len(chunk) > _RESPONSE_LIMIT:
                        raise ValueError
                    data.extend(chunk)
                result = json.loads(data)
                if not isinstance(result, dict):
                    raise ValueError
                return result

    async def run(self, call: Awaitable[_T]) -> _T:
        try:
            with anyio.fail_after(self.client._timeout) as scope:
                self.deadline = scope.deadline
                result = await call
                self._check_deadline()
                return result
        except _Failure as error:
            reason, message = error.reason, str(error)
        except (TimeoutError, httpx2.TimeoutException):
            reason, message = "timeout", "A2A operation timed out"
        except httpx2.HTTPStatusError as error:
            # A caller's response hook may have checked the status inside send().
            if error.response.status_code in (401, 403):
                reason, message = "authorization", "A2A access denied"
            elif error.response.is_error:
                reason, message = "remote", "A2A peer returned an HTTP error"
            else:
                reason, message = "protocol", "Unexpected A2A HTTP status"
        except httpx2.RequestError:
            reason, message = "transport", "A2A HTTP request failed"
        except Exception:
            # Discard private transport details and peer payloads, including exception context.
            reason, message = "protocol", "Invalid A2A exchange"
        raise A2AError(message, reason=reason, outcome_unknown=self.outcome_unknown)

    async def discover(self) -> AgentCard:
        card = AgentCard()
        if self.client._card_url is None:
            card.CopyFrom(self.client._card)
        else:
            data = await self._fetch(self.client._card_url, client=self.client._card_http)
            _parse_response(data, card)
            self.client._validate(card)
        return card

    async def rpc(self, rpc_id: str, body: bytes, *, mutating: bool) -> dict[str, Any]:
        if self.client._card_url is not None:
            await self.discover()
        reply = await self._fetch(
            self.client._url, body=body, client=self.client._http, mutating=mutating
        )
        if reply.get("jsonrpc") != "2.0" or reply.get("id") != rpc_id:
            raise ValueError
        if "error" in reply:
            if "result" in reply or not isinstance(reply["error"], dict):
                raise ValueError
            raise _Failure("remote", "A2A peer returned an RPC error")
        result = reply.get("result")
        if not isinstance(result, dict):
            raise ValueError
        return result

    async def read(self, task_id: str, context_id: str | None) -> Task:
        try:
            result = await self.rpc(
                *_encode_rpc("GetTask", GetTaskRequest(id=task_id, history_length=0)),
                mutating=False,
            )
            return _parse_task(result, task_id, context_id or "")
        finally:
            del task_id, context_id

    async def cancel(self, request: CancelTaskRequest, context_id: str | None) -> Task:
        try:
            if context_id is not None:
                await self.read(request.id, context_id)
            result = await self.rpc(*_encode_rpc("CancelTask", request), mutating=True)
            return _parse_task(result, request.id, context_id or "")
        finally:
            del request, context_id

    async def send(self, request: SendMessageRequest) -> Message | Task:
        encoded = None
        try:
            # Check the complete caller-supplied envelope before discovery or a task read.
            encoded = _encode_rpc("SendMessage", request)
            if request.message.task_id:
                task = await self.read(request.message.task_id, request.message.context_id)
                if task.status.state != TaskState.TASK_STATE_INPUT_REQUIRED:
                    raise _Failure("request", "Task is not waiting for input")
                context_id = task.context_id
                if len(context_id) > _REQUEST_LIMIT:
                    raise _Failure("request", _REQUEST_TOO_LARGE)
                if context_id and not request.message.context_id:
                    request.message.context_id = context_id
                    encoded = _encode_rpc("SendMessage", request)
                del task, context_id
            result = await self.rpc(*encoded, mutating=True)
            sent = request.message
        finally:
            del request, encoded
        if ("task" in result) == ("message" in result):
            raise ValueError
        if "task" in result:
            return _parse_task(result["task"], sent.task_id, sent.context_id)
        message = result["message"]
        role = message["role"]
        if role != "ROLE_AGENT" and not (type(role) is int and role == Role.ROLE_AGENT):
            raise ValueError
        reply = Message()
        _parse_response(message, reply)
        if (
            not reply.message_id.strip()
            or (reply.context_id and not reply.context_id.strip())
            or (sent.task_id and reply.task_id != sent.task_id)
            or (sent.context_id and reply.context_id != sent.context_id)
        ):
            raise ValueError
        _validate_parts(reply.parts)
        return reply


def _parse_json_container(
    data: dict[str, Any] | list[Any], target: struct_pb2.Struct | struct_pb2.Value
) -> None:
    # Populate containers in place so a peer's key is never part of a descendant's diagnostic path.
    if isinstance(data, dict):
        obj = target if isinstance(target, struct_pb2.Struct) else target.struct_value
        obj.SetInParent()
        for key, value in data.items():
            if isinstance(value, (dict, list)):
                _parse_json_container(value, obj.fields[key])
            else:
                obj[key] = value
    elif isinstance(target, struct_pb2.Value):
        items = target.list_value
        items.SetInParent()
        for value in data:
            if isinstance(value, (dict, list)):
                _parse_json_container(value, items.values.add())
            else:
                items.append(value)
    else:
        raise ValueError


def _parse_response(data: object, message: Protobuf) -> None:
    if not isinstance(data, dict):
        ParseDict(data, message, ignore_unknown_fields=True)
        return

    # Empty containers preserve protobuf's field and oneof checks without carrying ancestor keys.
    fields = {field.json_name: field for field in message.DESCRIPTOR.fields}
    nested: list[tuple[str, Any]] = []
    for name, value in data.items():
        field = fields.get(name) or message.DESCRIPTOR.fields_by_name.get(name)
        if field is None or field.message_type is None:
            continue
        child = field.message_type
        if child.GetOptions().map_entry and child.fields_by_name["value"].message_type is None:
            continue
        if isinstance(value, (dict, list)):
            nested.append((field.name, value))
            data[name] = {} if isinstance(value, dict) else []
        elif value is None and any(previous == field.name for previous, _ in nested):
            # Only replay a clear that supersedes an already deferred field spelling.
            nested.append((field.name, None))

    ParseDict(data, message, ignore_unknown_fields=True)
    # A later field spelling can replace or clear an earlier map or repeated field.
    for name, value in nested:
        message.ClearField(name)
        if value is None:
            continue
        target = getattr(message, name)
        if isinstance(target, (struct_pb2.Struct, struct_pb2.Value)):
            _parse_json_container(value, target)
        elif isinstance(target, Protobuf):
            target.SetInParent()
            _parse_response(value, target)
        else:
            # ParseDict can silently accept [] or "" as an empty card entry.
            if isinstance(message, (AgentCard, AgentCapabilities, AgentSkill, SecurityRequirement)):
                entries = value if isinstance(value, list) else value.values()
                if any(not isinstance(item, dict) for item in entries):
                    raise ValueError
            if isinstance(value, list):
                for item in value:
                    _parse_response(item, target.add())
            else:
                for key, item in value.items():
                    _parse_response(item, target[key])


def _parse_task(data: dict[str, Any], task_id: str, context_id: str) -> Task:
    # Protobuf can truncate fractional JSON numbers to a valid enum before a continuation.
    state = data["status"]["state"]
    if state not in TaskState.keys() and not (type(state) is int and state in TaskState.values()):
        raise ValueError
    task = Task()
    _parse_response(data, task)
    if (
        not task.id.strip()
        or (task.context_id and not task.context_id.strip())
        or not task.status.state
        or (task_id and task.id != task_id)
        or (context_id and task.context_id != context_id)
    ):
        raise ValueError
    return task


class A2AClient:
    """Use a fixed RPC URL with a card snapshot or a card refreshed before each RPC.

    Use separate caller-owned HTTP clients for RPCs and card retrieval, each
    without retries or replaying authentication. The operation timeout overrides its defaults.
    Local cancellation propagates without attempting to stop remote work.
    """

    def __init__(
        self,
        *,
        rpc_url: str,
        card: AgentCard | None = None,
        card_url: str | None = None,
        http_client: httpx2.AsyncClient | None = None,
        timeout: float = 30,
        card_http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        origin = _origin(rpc_url)
        if (card is None) == (card_url is None):
            raise ValueError("Supply exactly one of card and card_url")
        if card_url is not None and _origin(card_url) != origin:
            raise ValueError("The card must share the RPC origin")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Expected a finite positive timeout")
        if card_http_client is not None and (card_url is None or card_http_client is http_client):
            raise ValueError("Use a separate card HTTP client with card_url")
        self._card_http = card_http_client
        self._card = AgentCard()
        self._url = rpc_url
        self._card_url = card_url
        self._http = http_client
        self._timeout = timeout
        if card is not None:
            self._validate(card)
            self._card.CopyFrom(card)

    def _validate(self, card: AgentCard) -> None:
        if any(ext.required for ext in card.capabilities.extensions) or not any(
            i.url == self._url
            and i.protocol_binding == "JSONRPC"
            and re.fullmatch(r"1\.0(?:\.[0-9]+)?", i.protocol_version)
            and not i.tenant
            for i in card.supported_interfaces
        ):
            raise ValueError(
                "Expected the approved A2A 1.0 JSON-RPC interface without required extensions"
            )

    async def discover(self) -> AgentCard:
        """Fetch and validate the current card or return a copy of the configured snapshot."""
        operation = _Operation(self)
        return await operation.run(operation.discover())

    async def send_message(
        self,
        content: str | Sequence[Part],
        *,
        context_id: str | None = None,
        message_id: str | None = None,
        return_immediately: bool = False,
        accepted_output_modes: Sequence[str] = (),
    ) -> Message | Task:
        """Start a request, optionally in a known conversation. The peer can reply directly."""
        operation = _Operation(self)
        call = operation.send(
            _request(content, message_id, context_id, return_immediately, accepted_output_modes)
        )
        return await operation.run(call)

    async def continue_task(
        self,
        content: str | Sequence[Part],
        *,
        task_id: str,
        context_id: str | None = None,
        message_id: str | None = None,
        return_immediately: bool = False,
        accepted_output_modes: Sequence[str] = (),
    ) -> Message | Task:
        """Answer an input request. The peer may change state after the preliminary check."""
        operation = _Operation(self)
        call = operation.send(
            _request(
                content,
                message_id,
                context_id,
                return_immediately,
                accepted_output_modes,
                task_id=_identifier(task_id),
            )
        )
        return await operation.run(call)

    async def get_task(self, task_id: str, *, context_id: str | None = None) -> Task:
        """Read once using the stored task ID and optionally check the conversation."""
        try:
            _check_request_size(len(_identifier(task_id)))
            if context_id is not None:
                _identifier(context_id)
            operation = _Operation(self)
            call = operation.read(task_id, context_id)
        finally:
            # refresh_task may have decoded both strings from a caller-owned Task.
            del task_id, context_id
        return await operation.run(call)

    async def refresh_task(self, task: Task) -> Task:
        """Read a task from this peer again, checking its context when available."""
        _check_request_size(len(_identifier(task.id)))
        return await self.get_task(task.id, context_id=task.context_id or None)

    async def cancel_task(self, task_id: str, *, context_id: str | None = None) -> Task:
        """Check a supplied context first. Inspect the returned state to confirm cancellation."""
        _check_request_size(len(_identifier(task_id)))
        operation = _Operation(self)
        call = operation.cancel(
            CancelTaskRequest(id=task_id),
            _identifier(context_id) if context_id is not None else None,
        )
        return await operation.run(call)
