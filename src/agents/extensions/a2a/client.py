"""One-shot, typed calls to an application-selected A2A 1.0 JSON-RPC interface."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable
from typing import TypeVar

import anyio
import httpx2
from a2a.client import A2AClientTimeoutError, ClientCallContext
from a2a.client.transports import JsonRpcTransport
from a2a.helpers.proto_helpers import new_text_message
from a2a.types import (
    AgentCard,
    CancelTaskRequest,
    GetTaskRequest,
    Message,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    Task,
)

from ...exceptions import AgentsException

_T = TypeVar("_T")


class A2AError(AgentsException):
    """A failed exchange. A send or cancellation may already have taken effect."""


async def _exchange(operation: Awaitable[_T], timeout_seconds: float) -> _T:
    try:
        with anyio.fail_after(timeout_seconds):
            return await operation
    except A2AError:
        raise
    except (TimeoutError, A2AClientTimeoutError):
        reason = "A2A request timed out"
    except Exception:
        # Peer error text and transport exceptions may contain private application data.
        reason = "A2A request failed"
    raise A2AError(reason)


def _check_task(task: Task, task_id: str | None, context_id: str | None) -> Task:
    if (
        not task.id
        or not task.status.state
        or (task_id and task.id != task_id)
        or (context_id and task.context_id != context_id)
    ):
        raise A2AError("Unexpected A2A task identity or status")
    return task


class A2AClient:
    """Call one approved peer using its official JSON-RPC transport.

    The caller supplies the card and owns the dedicated HTTP client, its authentication,
    connection policy, and lifetime. Use a separate client for card discovery. The adapter
    does not poll, retry, or cancel remote tasks on local cancellation. Treat returned
    protobufs as untrusted, private data and select what to expose to a model.
    """

    def __init__(
        self,
        *,
        card: AgentCard,
        rpc_url: str,
        http_client: httpx2.AsyncClient,
        timeout: float = 30,
    ) -> None:
        try:
            url = httpx2.URL(rpc_url)
        except httpx2.InvalidURL:
            url = None
        if (
            url is None
            or not url.host
            or url.userinfo
            or url.query
            or url.fragment
            or not (
                url.scheme == "https" or (url.scheme == "http" and url.host in {"127.0.0.1", "::1"})
            )
        ):
            raise ValueError(
                "Use a fixed HTTPS or loopback RPC URL without credentials or parameters"
            )
        if http_client.follow_redirects:
            raise ValueError("Disable redirects on the RPC client")
        if not any(
            i.url == rpc_url
            and i.protocol_binding == "JSONRPC"
            and i.protocol_version == "1.0"
            and not i.tenant
            for i in card.supported_interfaces
        ):
            raise ValueError("The card must advertise the approved A2A 1.0 JSON-RPC URL")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        self._transport = JsonRpcTransport(http_client, card, rpc_url, is_shared_httpx=True)
        self._timeout = timeout

    def _context(self) -> ClientCallContext:
        return ClientCallContext(service_parameters={"A2A-Version": "1.0"})

    async def send_message(
        self,
        message: str | Message,
        *,
        context_id: str | None = None,
        task_id: str | None = None,
        return_immediately: bool = False,
    ) -> Message | Task:
        """Send once. Supply a user Message for structured input or an application message ID.

        For text, pass context_id for another request in a conversation or task_id to
        answer an interrupted task. For a Message, place both identifiers on the message.
        """
        if isinstance(message, str):
            if not message.strip() or context_id == "" or task_id == "":
                raise ValueError("Text and supplied identifiers must not be empty")
            message = new_text_message(
                message, role=Role.ROLE_USER, context_id=context_id, task_id=task_id
            )
        elif context_id is not None or task_id is not None:
            raise ValueError("Set identifiers on the Message itself")
        if not message.message_id or message.role != Role.ROLE_USER or not message.parts:
            raise ValueError("Expected a user Message with an ID and parts")
        request = SendMessageRequest(
            message=message,
            configuration=SendMessageConfiguration(
                return_immediately=return_immediately, history_length=0
            ),
        )
        # The protobuf constructor copies the caller's mutable message before the await.
        sent = request.message
        response = await _exchange(
            self._transport.send_message(request, context=self._context()), self._timeout
        )
        if response.HasField("task"):
            return _check_task(response.task, sent.task_id, sent.context_id)
        reply = response.message
        if (
            reply.role != Role.ROLE_AGENT
            or not reply.message_id
            or not reply.parts
            or (sent.context_id and reply.context_id != sent.context_id)
            or (sent.task_id and reply.task_id != sent.task_id)
        ):
            raise A2AError("Unexpected A2A message")
        return reply

    async def get_task(self, task_id: str, *, context_id: str | None = None) -> Task:
        """Read once, checking the context when known."""
        if not task_id or context_id == "":
            raise ValueError("Task and supplied context identifiers must not be empty")
        return await _exchange(self._get_task(task_id, context_id), self._timeout)

    async def _get_task(self, task_id: str, context_id: str | None) -> Task:
        task = await self._transport.get_task(
            GetTaskRequest(id=task_id, history_length=0), context=self._context()
        )
        return _check_task(task, task_id, context_id)

    async def cancel_task(self, task_id: str, *, context_id: str | None = None) -> Task:
        """Request cancellation once. Check the returned status before assuming work stopped."""
        if not task_id or context_id == "":
            raise ValueError("Task and supplied context identifiers must not be empty")

        async def cancel() -> Task:
            if context_id is not None:
                await self._get_task(task_id, context_id)
                # Deliver pending local cancellation before issuing the mutating request.
                await asyncio.sleep(0)
            return await self._transport.cancel_task(
                CancelTaskRequest(id=task_id), context=self._context()
            )

        return _check_task(await _exchange(cancel(), self._timeout), task_id, context_id)
