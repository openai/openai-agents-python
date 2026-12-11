"""Call an application-approved A2A 1.0 JSON-RPC peer from an async function tool."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import uuid4

import httpx2
from pydantic import TypeAdapter

from ..exceptions import AgentsException

__all__ = ["A2AClient", "A2AError"]

_REQUEST_BYTES = 65_536
_RESPONSE_BYTES = 1_048_576
_object: TypeAdapter[dict[str, Any]] = TypeAdapter(dict[str, Any])
_Reason = Literal["request", "authorization", "timeout", "transport", "protocol", "remote"]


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


def _task(value: Any) -> dict[str, Any]:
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
    return task


def _message_params(text: str, message_id: str, return_immediately: bool) -> dict[str, Any]:
    if (
        not _identifier(text)
        or not _identifier(message_id)
        or not isinstance(return_immediately, bool)
        or len(text) + len(message_id) > _REQUEST_BYTES
    ):
        raise A2AError("request")
    params: dict[str, Any] = {
        "message": {
            "messageId": message_id,
            "role": "ROLE_USER",
            "parts": [{"text": text}],
        },
        "configuration": {"acceptedOutputModes": ["text/plain"], "historyLength": 0},
    }
    if return_immediately:
        params["configuration"]["returnImmediately"] = True
    return params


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


async def _bounded(operation: Awaitable[dict[str, Any]], timeout: float) -> dict[str, Any]:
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
    """Send text to one A2A peer using its approved RPC URL and Agent Card.

    Provide either `card_json` as bytes or a same-origin `card_url`.
    The application sets the destination, credentials, DNS and network policy.
    Each token provider must check current grants for its own URL without blocking.

    The client checks routing, response envelopes and identity fields. It returns
    dictionaries with the original wire keys, including any task artifacts.
    Treat peer data as private and untrusted. Select the fields you need before
    passing a result to a model, trace or session.

    Each operation has one deadline and performs no retries or polling. Supply a unique
    message ID for each send and reconcile uncertain delivery before trying again.
    Use a task ID and any context ID only with the client and authenticated owner that
    received them. The peer must enforce ownership.

    Local cancellation leaves remote work running. Call `cancel_task` to request a stop.
    Streaming, tenant routing, file transfer and serving are unsupported.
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
        interfaces = card.get("supportedInterfaces")
        if not isinstance(interfaces, list) or not any(
            isinstance(interface, dict)
            and interface.get("url") == self.rpc_url
            and interface.get("protocolBinding") == "JSONRPC"
            and interface.get("protocolVersion") == "1.0"
            and not interface.get("tenant")
            for interface in interfaces
        ):
            raise A2AError("protocol")
        return card

    async def send_message(
        self, text: str, *, message_id: str, return_immediately: bool = False
    ) -> dict[str, Any]:
        """Send once, returning the message or task payload with its original wire keys.

        Set return_immediately=True to receive a task before processing finishes.
        By default, the peer waits for a terminal or interrupted state.
        """
        return await _bounded(
            self._exchange("SendMessage", _message_params(text, message_id, return_immediately)),
            self.timeout,
        )

    async def continue_task(
        self,
        text: str,
        *,
        message_id: str,
        task_id: str,
        context_id: str | None = None,
        return_immediately: bool = False,
    ) -> dict[str, Any]:
        """Continue an A2A task that requires input.

        Supply a fresh message_id and task_id, plus context_id when present, from the same
        authorized owner. The client checks for TASK_STATE_INPUT_REQUIRED and sends one
        text message within a shared deadline. The peer enforces ownership and may
        change state after the check. The reply must match the task and any known context.
        Set return_immediately=True to receive the updated task before processing finishes.

        The client never retries a send. Use get_task to reconcile an uncertain
        outcome before sending again.
        """
        if not _identifier(task_id) or (context_id is not None and not _identifier(context_id)):
            raise A2AError("request")
        params = _message_params(text, message_id, return_immediately)
        params["message"]["taskId"] = task_id
        if len(task_id) + len(context_id or "") > _REQUEST_BYTES:
            raise A2AError("request")

        async def request() -> dict[str, Any]:
            task = await self._exchange("GetTask", {"id": task_id, "historyLength": 0})
            if (
                task["id"] != task_id
                or (context_id is not None and task.get("contextId") != context_id)
                or task["status"]["state"] != "TASK_STATE_INPUT_REQUIRED"
            ):
                raise A2AError("protocol")
            known_context = context_id or task.get("contextId")
            if known_context:
                params["message"]["contextId"] = known_context
            return await self._exchange("SendMessage", params)

        return await _bounded(request(), self.timeout)

    async def refresh_task(self, task: dict[str, Any]) -> dict[str, Any]:
        """Read a previously returned task once using the same client and authorized owner."""
        if not isinstance(task, dict) or "status" not in task:
            raise A2AError("request")
        task_id, context_id = task.get("id"), task.get("contextId")
        del task
        if not isinstance(task_id, str) or (
            context_id is not None and not isinstance(context_id, str)
        ):
            raise A2AError("request")
        return await self.get_task(task_id=task_id, context_id=context_id or None)

    async def get_task(self, *, task_id: str, context_id: str | None = None) -> dict[str, Any]:
        """Read once by ID and check the context ID when supplied."""
        return await self._task_request(task_id, context_id, cancel=False)

    async def cancel_task(self, *, task_id: str, context_id: str | None = None) -> dict[str, Any]:
        """Read the task, then request cancellation once within the same deadline.

        Check context_id when supplied and preserve any context returned by the read.

        Use an authorized task reference. The peer enforces ownership and may reject
        cancellation. Inspect the returned status before assuming remote work stopped.
        If delivery is uncertain, use get_task to reconcile the outcome.
        """
        return await self._task_request(task_id, context_id, cancel=True)

    async def _task_request(
        self, task_id: str, context_id: str | None, *, cancel: bool
    ) -> dict[str, Any]:
        if (
            not _identifier(task_id)
            or (context_id is not None and not _identifier(context_id))
            or len(task_id) > _REQUEST_BYTES
        ):
            raise A2AError("request")

        async def request() -> dict[str, Any]:
            task = await self._exchange("GetTask", {"id": task_id, "historyLength": 0})
            if task["id"] != task_id or (
                context_id is not None and task.get("contextId") != context_id
            ):
                raise A2AError("protocol")
            if cancel:
                known_context = context_id or task.get("contextId")
                task = await self._exchange("CancelTask", {"id": task_id})
                if task["id"] != task_id or (
                    known_context and task.get("contextId") != known_context
                ):
                    raise A2AError("protocol")
            return task

        return await _bounded(request(), self.timeout)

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
        result = _object.validate_python(reply["result"])
        if method in {"GetTask", "CancelTask"}:
            return _task(result)
        if len(result) != 1:
            raise A2AError("protocol")
        if "task" not in result and "message" not in result:
            raise A2AError("protocol")
        sent = params["message"]
        if "taskId" in sent:
            # The wire envelope determines which ID to check, even with extra fields.
            payload = _object.validate_python(result.get("task", result.get("message")))
            key = "id" if "task" in result else "taskId"
            if payload.get(key) != sent["taskId"] or (
                "contextId" in sent and payload.get("contextId") != sent["contextId"]
            ):
                raise A2AError("protocol")
        if "task" in result:
            return _task(result["task"])
        message = _object.validate_python(result["message"])
        parts = message.get("parts")
        if (
            message.get("role") != "ROLE_AGENT"
            or not _identifier(message.get("messageId"))
            or not isinstance(parts, list)
            or not parts
            or any(
                not isinstance(part, dict)
                or len({"text", "data", "raw", "url"}.intersection(part)) != 1
                for part in parts
            )
        ):
            raise A2AError("protocol")
        return message
