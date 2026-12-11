"""Inspect the real A2A JSON-RPC wire through a deterministic HTTP transport."""

import asyncio
import json

import httpx2
import pytest
from a2a.types import AgentCard, AgentInterface, Message, Task

from agents.extensions.a2a import A2AClient, A2AError

URL = "https://inventory.example/rpc"
CARD = AgentCard(
    supported_interfaces=[
        AgentInterface(url=URL, protocol_binding="JSONRPC", protocol_version="1.0")
    ]
)


@pytest.mark.asyncio
async def test_task_without_context_and_nonblocking_dispatch() -> None:
    methods = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert str(request.url) == URL
        assert request.headers["A2A-Version"] == "1.0"
        body = json.loads(request.content)
        methods.append(body["method"])
        result = {"id": "job", "status": {"state": "TASK_STATE_WORKING"}}
        if body["method"] == "SendMessage":
            assert body["params"]["configuration"]["returnImmediately"]
            assert body["params"]["message"]["role"] == "ROLE_USER"
            result = {"task": result}
        else:
            assert body["params"]["id"] == "job"
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        client = A2AClient(card=CARD, rpc_url=URL, http_client=http)
        result = await client.send_message("check", return_immediately=True)
        assert isinstance(result, Task) and not result.context_id
        assert await client.get_task(result.id) == result
        await client.cancel_task(result.id)
        assert methods == ["SendMessage", "GetTask", "CancelTask"]
        assert not http.is_closed


@pytest.mark.asyncio
async def test_direct_reply_and_context_followup() -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        message = body["params"]["message"]
        assert message["contextId"] == "conversation" and "taskId" not in message
        reply = {
            "contextId": "conversation",
            "messageId": "m",
            "role": "ROLE_AGENT",
            "parts": [{"text": "green"}],
        }
        return httpx2.Response(
            200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"message": reply}}
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        client = A2AClient(card=CARD, rpc_url=URL, http_client=http)
        result = await client.send_message("What color?", context_id="conversation")
        assert isinstance(result, Message) and result.parts[0].text == "green"


@pytest.mark.asyncio
async def test_no_send_on_mismatch_and_no_retry_on_lost_reply() -> None:
    attempts = []

    def drop(request: httpx2.Request) -> httpx2.Response:
        attempts.append(request.url)
        raise httpx2.ReadError("private")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(drop)) as http:
        with pytest.raises(ValueError, match="HTTPS") as invalid:
            A2AClient(card=CARD, rpc_url="https://inventory.example:bad/rpc", http_client=http)
        assert invalid.value.__context__ is None
        with pytest.raises(ValueError, match="advertise"):
            A2AClient(card=CARD, rpc_url=URL + "/other", http_client=http)
        with pytest.raises(A2AError) as error:
            await A2AClient(card=CARD, rpc_url=URL, http_client=http).send_message("check")
        assert error.value.__context__ is None and "private" not in str(error.value)
        assert len(attempts) == 1


@pytest.mark.asyncio
async def test_mismatched_context_stops_before_cancel() -> None:
    methods = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        methods.append(body["method"])
        result = {"id": "job", "contextId": "other", "status": {"state": "TASK_STATE_WORKING"}}
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        client = A2AClient(card=CARD, rpc_url=URL, http_client=http)
        with pytest.raises(A2AError, match="identity"):
            await client.cancel_task("job", context_id="expected")
        assert methods == ["GetTask"]


@pytest.mark.asyncio
async def test_caller_cancellation_after_read_prevents_remote_cancel() -> None:
    methods = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        methods.append(body["method"])
        # Schedule cancellation at the instant the guarded read completes.
        if body["method"] == "GetTask":
            asyncio.get_running_loop().call_soon(caller.cancel)
        result = {"id": "job", "contextId": "known", "status": {"state": "TASK_STATE_WORKING"}}
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        client = A2AClient(card=CARD, rpc_url=URL, http_client=http)
        caller = asyncio.create_task(client.cancel_task("job", context_id="known"))
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert methods == ["GetTask"]


@pytest.mark.asyncio
async def test_timeout_does_not_retry() -> None:
    attempts = []

    async def block(request: httpx2.Request) -> httpx2.Response:
        attempts.append(request.url)
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(block)) as http:
        client = A2AClient(card=CARD, rpc_url=URL, http_client=http, timeout=0.1)
        with pytest.raises(A2AError, match="timed out"):
            await client.send_message("check")
        assert len(attempts) == 1
