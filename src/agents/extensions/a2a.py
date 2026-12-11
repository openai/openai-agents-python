"""Call an application-approved A2A 1.0 JSON-RPC peer from an async function tool."""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar
from uuid import uuid4

import httpx2
from pydantic import TypeAdapter

from ..exceptions import AgentsException

__all__ = ["A2AClient", "A2AError", "A2AMessage", "A2ATask"]

_REQUEST_BYTES = 65_536
_RESPONSE_BYTES = 1_048_576
_object: TypeAdapter[dict[str, Any]] = TypeAdapter(dict[str, Any])
_T = TypeVar("_T")
_Reason = Literal["request", "authorization", "timeout", "transport", "protocol", "remote"]


class A2AMessage(dict[str, Any]):
    """A direct reply from the peer. Read its content from `message["parts"]`."""


class A2ATask(dict[str, Any]):
    """A remote task. Check `task["status"]["state"]` before using its artifacts."""


class A2AError(AgentsException):
    """A failed A2A operation. A failed send may still have reached the peer.

    Use `@tool(failure_error_function=None)` to catch this error outside `Runner.run`.
    Inspect `reason` without logging the exception's run data.
    """

    def __init__(self, reason: _Reason) -> None:
        self.reason: _Reason = reason
        super().__init__(f"A2A {reason} error")


def _origin(value: str) -> tuple[str, str, int | None]:
    url = httpx2.URL(value)
    if (
        not url.host
        or url.userinfo
        or "?" in value
        or "#" in value
        or not (
            url.scheme == "https" or (url.scheme == "http" and url.host in {"127.0.0.1", "::1"})
        )
    ):
        raise ValueError("Use an approved HTTPS or loopback URL without credentials or parameters")
    return url.scheme, url.host, url.port


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _task(value: Any) -> A2ATask:
    task = _object.validate_python(value)
    status = task.get("status")
    if (
        not _identifier(task.get("id"))
        or ("contextId" in task and not isinstance(task["contextId"], str))
        or not isinstance(status, dict)
        or not _identifier(status.get("state"))
        or status["state"] == "TASK_STATE_UNSPECIFIED"
    ):
        raise A2AError("protocol")
    return A2ATask(task)


def _valid_part(part: Any) -> bool:
    if not isinstance(part, dict):
        return False
    fields = {"text", "data", "raw", "url"}.intersection(part)
    # A data part can contain any JSON value, including null.
    return len(fields) == 1 and ("data" in fields or isinstance(part[fields.pop()], str))


def _message(value: Any) -> A2AMessage:
    message = _object.validate_python(value)
    parts = message.get("parts")
    if (
        message.get("role") != "ROLE_AGENT"
        or not _identifier(message.get("messageId"))
        or not _identifier(message.get("contextId"))
        or ("taskId" in message and not _identifier(message["taskId"]))
        or not isinstance(parts, list)
        or not parts
        or not all(_valid_part(part) for part in parts)
    ):
        raise A2AError("protocol")
    return A2AMessage(message)


def _check_identity(
    reply: A2AMessage | A2ATask, task_id: str | None, context_id: str | None
) -> None:
    # The envelope identifies the reply even when extra payload fields overlap.
    task_key = "id" if isinstance(reply, A2ATask) else "taskId"
    if task_id is not None and reply.get(task_key) != task_id:
        raise A2AError("protocol")
    if context_id is not None and reply.get("contextId") != context_id:
        raise A2AError("protocol")


def _message_params(
    text: str, message_id: str, context_id: str | None, return_immediately: bool
) -> dict[str, Any]:
    if (
        not _identifier(text)
        or not _identifier(message_id)
        or (context_id is not None and not _identifier(context_id))
        or not isinstance(return_immediately, bool)
        or len(text) + len(message_id) + len(context_id or "") > _REQUEST_BYTES
    ):
        raise A2AError("request")
    message: dict[str, Any] = {
        "messageId": message_id,
        "role": "ROLE_USER",
        "parts": [{"text": text}],
    }
    if context_id is not None:
        message["contextId"] = context_id
    configuration: dict[str, Any] = {"acceptedOutputModes": ["text/plain"], "historyLength": 0}
    if return_immediately:
        configuration["returnImmediately"] = True
    return {"message": message, "configuration": configuration}


async def _fetch(url: str, token: Callable[[], str] | None, body: bytes | None = None) -> bytes:
    headers = {"Accept-Encoding": "identity", "A2A-Version": "1.0"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token is not None:
        try:
            bearer = token()
            if not bearer or not all(0x21 <= ord(c) <= 0x7E for c in bearer):
                raise ValueError
        except Exception:
            raise A2AError("authorization") from None
        headers["Authorization"] = f"Bearer {bearer}"

    # Keep cookies, redirects and ambient proxy settings out of both requests.
    async with httpx2.AsyncClient(trust_env=False, follow_redirects=False, timeout=None) as client:
        async with client.stream(
            "GET" if body is None else "POST", url, content=body, headers=headers
        ) as response:
            if response.status_code in (401, 403):
                raise A2AError("authorization")
            if response.status_code != 200:
                raise A2AError("remote")
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise A2AError("protocol")
            data = bytearray()
            async for chunk in response.aiter_raw():
                if len(data) + len(chunk) > _RESPONSE_BYTES:
                    raise A2AError("protocol")
                data.extend(chunk)
    return bytes(data)


async def _bounded(operation: Awaitable[_T], timeout: float) -> _T:
    try:
        return await asyncio.wait_for(operation, timeout)
    except asyncio.CancelledError as exc:
        raise exc.with_traceback(None) from None
    except asyncio.TimeoutError:
        failure = A2AError("timeout")
    except A2AError as exc:
        failure = A2AError(exc.reason)
    except httpx2.HTTPError:
        failure = A2AError("transport")
    except Exception:
        failure = A2AError("protocol")
    # Discard dependency exceptions rather than retaining private response frames.
    raise failure


@dataclass(frozen=True, kw_only=True)
class A2AClient:
    """Call one application-approved Agent2Agent (A2A) 1.0 JSON-RPC endpoint.

    Set `rpc_url` and either pass the Agent Card as `card_json` bytes or set a
    same-origin `card_url`. Use HTTPS in production. The application controls DNS,
    network access and credentials. Each optional bearer token provider must check
    the current grant for its own URL without blocking.

    Each operation has one deadline (`timeout`, in seconds) and never polls or retries.
    A timeout or local cancellation can leave work running on the peer. Reconcile an
    uncertain send before trying again, even if you supplied a unique message ID.

    The client checks routing, reply envelopes and identity fields. Messages and
    tasks preserve the peer's original dictionary keys. Treat the contents as
    private, untrusted data. Select what to pass to a model, trace or session.
    A peer can omit a task's context ID or send an empty string. Use
    `task.get("contextId") or None` when storing that optional ID.
    Keep task and context IDs with the authenticated owner and the client that
    received them. The peer must enforce access to each task and conversation.

    The client sends text. It does not serve agents, stream, route by tenant,
    transfer files or negotiate extensions.
    """

    rpc_url: str
    card_json: bytes | None = field(default=None, repr=False)
    card_url: str | None = None
    rpc_token_provider: Callable[[], str] | None = field(default=None, repr=False)
    card_token_provider: Callable[[], str] | None = field(default=None, repr=False)
    timeout: float = 10.0

    def __post_init__(self) -> None:
        origin = _origin(self.rpc_url)
        if (self.card_json is None) == (self.card_url is None):
            raise ValueError("Provide exactly one of card_json and card_url")
        if self.card_url is not None:
            if _origin(self.card_url) != origin:
                raise ValueError("The card and RPC URLs must share an origin")
        elif self.card_token_provider is not None:
            raise ValueError("card_token_provider requires card_url")
        if self.rpc_token_provider is not None and not callable(self.rpc_token_provider):
            raise TypeError("rpc_token_provider must be callable")
        if self.card_token_provider is not None and not callable(self.card_token_provider):
            raise TypeError("card_token_provider must be callable")
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("timeout must be positive and finite")

    async def discover(self) -> dict[str, Any]:
        """Read the configured card once and require its approved JSON-RPC 1.0 interface."""
        return await _bounded(self._discover(), self.timeout)

    async def _discover(self) -> dict[str, Any]:
        raw = self.card_json
        if raw is None:
            assert self.card_url is not None
            raw = await _fetch(self.card_url, self.card_token_provider)
        if len(raw) > _RESPONSE_BYTES:
            raise A2AError("protocol")
        card = _object.validate_json(raw)
        extensions = card.get("capabilities", {}).get("extensions", [])
        if not isinstance(extensions, list) or any(
            not isinstance(extension, dict) or extension.get("required", False) is not False
            for extension in extensions
        ):
            raise A2AError("protocol")
        interfaces = card.get("supportedInterfaces")
        if not isinstance(interfaces, list) or not any(
            isinstance(interface, dict)
            and interface.get("url") == self.rpc_url
            and interface.get("protocolBinding") == "JSONRPC"
            and isinstance(version := interface.get("protocolVersion"), str)
            and re.fullmatch(r"1\.0(?:\.[0-9]+)?", version)
            and interface.get("tenant", "") == ""
            for interface in interfaces
        ):
            raise A2AError("protocol")
        return card

    async def send_message(
        self,
        text: str,
        *,
        message_id: str,
        context_id: str | None = None,
        return_immediately: bool = False,
    ) -> A2AMessage | A2ATask:
        """Send text once with a fresh message ID.

        Omit `context_id` to start a conversation. To start a new turn in a known
        conversation, use the context ID from an earlier reply to the same user.

        By default the peer waits until the task finishes or needs input or authorization.
        Set `return_immediately=True` to request a task while work continues. A peer
        can still return a direct message. Use `isinstance(reply, A2ATask)` to tell
        which reply you received.
        """
        params = _message_params(text, message_id, context_id, return_immediately)
        return await _bounded(self._send(params), self.timeout)

    async def continue_task(
        self,
        text: str,
        *,
        message_id: str,
        task_id: str,
        context_id: str | None = None,
        return_immediately: bool = False,
    ) -> A2AMessage | A2ATask:
        """Answer a task that requested input, using a fresh message ID.

        Pass the task ID and its context ID if present. The client checks the current
        task for `TASK_STATE_INPUT_REQUIRED` before it sends your answer. The peer can
        change state after the check. As in `send_message`, set `return_immediately=True`
        to request an early reply.
        """
        params = _message_params(text, message_id, context_id, return_immediately)

        async def request() -> A2AMessage | A2ATask:
            task = await self._read_task(task_id, context_id)
            if task["status"]["state"] != "TASK_STATE_INPUT_REQUIRED":
                raise A2AError("protocol")
            params["message"]["taskId"] = task_id
            if task.get("contextId"):
                params["message"]["contextId"] = task["contextId"]
            return await self._send(params)

        return await _bounded(request(), self.timeout)

    async def refresh_task(self, task: dict[str, Any]) -> A2ATask:
        """Read a task returned by this client once. Use `get_task` for stored IDs."""
        if (
            not isinstance(task, dict)
            or isinstance(task, A2AMessage)
            or "status" not in task
            or ("contextId" in task and not isinstance(task["contextId"], str))
        ):
            raise A2AError("request")
        task_id, context_id = task.get("id", ""), task.get("contextId") or None
        del task
        return await self.get_task(task_id=task_id, context_id=context_id)

    async def get_task(self, *, task_id: str, context_id: str | None = None) -> A2ATask:
        """Read a task once. Pass its context ID when available to check the conversation."""
        return await _bounded(self._read_task(task_id, context_id), self.timeout)

    async def cancel_task(self, *, task_id: str, context_id: str | None = None) -> A2ATask:
        """Check the current task, then ask the peer to stop it within one deadline.

        Supply its context ID if present. Check the returned status before assuming
        the task stopped. If delivery is uncertain, use `get_task` to check again.
        """

        async def request() -> A2ATask:
            task = await self._read_task(task_id, context_id)
            result = _task(await self._exchange("CancelTask", {"id": task_id}))
            _check_identity(result, task_id, task.get("contextId") or None)
            return result

        return await _bounded(request(), self.timeout)

    async def _read_task(self, task_id: str, context_id: str | None) -> A2ATask:
        if (
            not _identifier(task_id)
            or (context_id is not None and not _identifier(context_id))
            or len(task_id) > _REQUEST_BYTES
        ):
            raise A2AError("request")
        task = _task(await self._exchange("GetTask", {"id": task_id, "historyLength": 0}))
        _check_identity(task, task_id, context_id)
        return task

    async def _send(self, params: dict[str, Any]) -> A2AMessage | A2ATask:
        result = await self._exchange("SendMessage", params)
        if result.keys() == {"task"}:
            reply: A2AMessage | A2ATask = _task(result["task"])
        elif result.keys() == {"message"}:
            reply = _message(result["message"])
        else:
            raise A2AError("protocol")
        sent = params["message"]
        _check_identity(reply, sent.get("taskId"), sent.get("contextId"))
        return reply

    async def _exchange(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        rpc_id = uuid4().hex
        body = json.dumps(
            {"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params},
            ensure_ascii=False,
        ).encode()
        if len(body) > _REQUEST_BYTES:
            raise A2AError("request")
        await self._discover()
        reply = _object.validate_json(await _fetch(self.rpc_url, self.rpc_token_provider, body))
        if reply.get("jsonrpc") != "2.0" or reply.get("id") != rpc_id:
            raise A2AError("protocol")
        if ("result" in reply) == ("error" in reply):
            raise A2AError("protocol")
        if "error" in reply:
            raise A2AError("remote")
        return _object.validate_python(reply["result"])
