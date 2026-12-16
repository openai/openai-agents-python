import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import anyio
import httpx2
import pytest
from a2a.types import AgentCard, AgentInterface, Message, Part, Task, TaskState
from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Value

from agents.extensions.a2a import A2AClient, A2AError

URL = "https://warehouse.example/rpc"
CARD = AgentCard(
    supported_interfaces=[
        AgentInterface(url=URL, protocol_binding="JSONRPC", protocol_version="1.0")
    ]
)


# A transport double exposes the JSON-RPC envelope and controls delivery failures.
@pytest.mark.asyncio
async def test_send() -> None:
    class VerifyReply(httpx2.Auth):
        requires_response_body = True

    def handle(request: httpx2.Request) -> httpx2.Response:
        rpc = json.loads(request.content)
        assert request.headers["A2A-Version"] == "1.0"
        assert rpc["params"]["message"]["parts"] == [{"text": "stock"}]

        async def body() -> AsyncIterator[bytes]:
            message = {"role": "ROLE_AGENT", "messageId": "r", "parts": [{"text": "seven"}]}
            yield envelope(request, {"message": message}).content

        return httpx2.Response(200, content=body())

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(handle), auth=VerifyReply()
    ) as http:
        reply = await A2AClient(rpc_url=URL, card=CARD, http_client=http).send_message("stock")
        assert isinstance(reply, Message) and reply.parts[0].text == "seven"


def envelope(request: httpx2.Request, result: dict[str, Any]) -> httpx2.Response:
    return httpx2.Response(
        200, json={"jsonrpc": "2.0", "id": json.loads(request.content)["id"], "result": result}
    )


def task(state: str = "INPUT_REQUIRED") -> dict[str, Any]:
    return {"id": "t", "contextId": "c", "status": {"state": f"TASK_STATE_{state}"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["task", "message", "card"])
async def test_nested_peer_data_preserves_long_keys_without_copying_each_level(kind: str) -> None:
    import tracemalloc

    key = "k" * 60_000
    leaf: dict[str, Any] = {"items": [None, True, 3.5, "ok", {}, []]}
    value: Any = leaf
    for _ in range(400):
        value = [value]
    metadata = {key: value}

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            card = MessageToDict(CARD)
            card["capabilities"] = {"extensions": [{"uri": "urn:test", "params": metadata}]}
            return httpx2.Response(200, json=card)
        if kind == "task":
            return envelope(request, {**task(), "metadata": metadata})
        part = {"data": [metadata]}
        message = {"role": "ROLE_AGENT", "messageId": "r", "parts": [part]}
        return envelope(request, {"message": message})

    transport = httpx2.MockTransport(handle)
    async with httpx2.AsyncClient(transport=transport) as http:
        measure = not tracemalloc.is_tracing()
        if measure:
            tracemalloc.start()
        try:
            reply: AgentCard | Task | Message
            if kind == "card":
                client = A2AClient(rpc_url=URL, card_url=URL + "/card", card_http_client=http)
                reply = await client.discover()
            else:
                client = A2AClient(rpc_url=URL, card=CARD, http_client=http)
                reply = (
                    await client.get_task("t")
                    if kind == "task"
                    else await client.send_message("stock")
                )
            if measure:
                # A copy of the key at each level alone would use over 22 MiB for this 60 KiB reply.
                assert tracemalloc.get_traced_memory()[1] < 4 * 1024 * 1024
        finally:
            if measure:
                tracemalloc.stop()

    if isinstance(reply, AgentCard):
        result = reply.capabilities.extensions[0].params
    elif isinstance(reply, Task):
        result = reply.metadata
    else:
        result = reply.parts[0].data.list_value.values[0].struct_value
    assert list(result) == [key]
    nested = result.fields[key]
    for _ in range(400):
        assert len(nested.list_value.values) == 1
        nested = nested.list_value.values[0]
    assert MessageToDict(nested) == leaf


@pytest.mark.asyncio
async def test_structured_reply_rejects_conflicting_part_content() -> None:
    def handle(request: httpx2.Request) -> httpx2.Response:
        part = {"text": "seven", "data": {"private": 7}}
        message = {"role": "ROLE_AGENT", "messageId": "r", "parts": [part]}
        return envelope(request, {"message": message})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        with pytest.raises(A2AError) as error:
            await A2AClient(rpc_url=URL, card=CARD, http_client=http).send_message("stock")
        assert error.value.reason == "protocol" and error.value.outcome_unknown
        assert error.value.__context__ is None and "private" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "last", "present"),
    [(None, {}, True), (None, "", True), ({}, None, False)],
)
async def test_card_security_maps_keep_nested_values_and_field_aliases(
    first: object, last: object, present: bool
) -> None:
    def handle(request: httpx2.Request) -> httpx2.Response:
        card = MessageToDict(CARD)
        card["security_schemes"] = {"old": {}}
        card["securitySchemes"] = {
            "current": {"api_key_security_scheme": first, "apiKeySecurityScheme": last}
        }
        card["security_requirements"] = [{"schemes": {"current": {"list": ["read", "write"]}}}]
        return httpx2.Response(200, json=card)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card_url=URL + "/card", card_http_client=http)
        result = await client.discover()
        assert list(result.security_schemes) == ["current"]
        assert result.security_schemes["current"].HasField("api_key_security_scheme") is present
        assert list(result.security_requirements[0].schemes["current"].list) == ["read", "write"]


@pytest.mark.asyncio
async def test_structured_resume_and_new_turn() -> None:
    calls = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        rpc = json.loads(request.content)
        calls.append(rpc)
        if rpc["method"] == "GetTask":
            return envelope(request, task())
        return envelope(request, {"task": task("FAILED" if len(calls) == 3 else "INPUT_REQUIRED")})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http)
        modes = ["application/json"]
        await client.send_message("select", accepted_output_modes=modes, return_immediately=True)
        value = Value()
        value.struct_value.update({"site": "east"})
        reply = await client.continue_task(
            [Part(data=value)], task_id="t", message_id="answer", accepted_output_modes=modes
        )
        assert isinstance(reply, Task) and reply.status.state == TaskState.TASK_STATE_FAILED
        await client.send_message("other", context_id="c")
    assert [c["method"] for c in calls] == ["SendMessage", "GetTask", "SendMessage", "SendMessage"]
    first, _, answer, new = [c["params"] for c in calls]
    assert first["configuration"]["returnImmediately"]
    assert (
        first["configuration"]["acceptedOutputModes"]
        == answer["configuration"]["acceptedOutputModes"]
        == modes
    )
    assert answer["message"] == {
        "role": "ROLE_USER",
        "taskId": "t",
        "contextId": "c",
        "messageId": "answer",
        "parts": [{"data": {"site": "east"}}],
    }
    assert "taskId" not in new["message"] and new["message"]["contextId"] == "c"
    assert first["message"]["messageId"] != new["message"]["messageId"]


@pytest.mark.asyncio
async def test_task_checks_before_mutation_and_readback() -> None:
    calls = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        method = json.loads(request.content)["method"]
        calls.append(method)
        return envelope(request, task("CANCELED" if method == "CancelTask" else "WORKING"))

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http)
        with pytest.raises(A2AError, match="not waiting"):
            await client.continue_task("east", task_id="t")
        with pytest.raises(A2AError) as error:
            await client.cancel_task("t", context_id="other")
        assert not error.value.outcome_unknown
        with pytest.raises(A2AError):
            await client.get_task("other")
        assert calls == ["GetTask"] * 3
        worker = A2AClient(rpc_url=URL, card=CARD, http_client=http)
        assert (await worker.get_task("t")).status.state == TaskState.TASK_STATE_WORKING
        assert (
            await worker.cancel_task("t", context_id="c")
        ).status.state == TaskState.TASK_STATE_CANCELED
        assert calls[-3:] == ["GetTask", "GetTask", "CancelTask"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["rpc", "wrong_id", "wrong_context", "large", "lost", "timeout"]
)
async def test_unknown_outcome(failure: str) -> None:
    calls = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        rpc = json.loads(request.content)
        calls.append(rpc["method"])
        if failure == "lost":
            raise httpx2.ReadError("private payload")
        if failure == "timeout":
            raise httpx2.ReadTimeout("private payload")
        if failure == "rpc":
            return httpx2.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc["id"],
                    "error": {"code": -32603, "message": "private payload"},
                },
            )
        response = {"jsonrpc": "2.0", "id": rpc["id"], "result": {"task": task()}}
        if failure == "wrong_id":
            response["id"] = "other"
        if failure == "large":
            response["padding"] = "x" * 1048576
        return httpx2.Response(200, json=response)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        with pytest.raises(A2AError) as error:
            await A2AClient(rpc_url=URL, card=CARD, http_client=http).send_message(
                "stock", context_id="other" if failure == "wrong_context" else "c"
            )
        assert error.value.outcome_unknown
        assert error.value.reason == {
            "rpc": "remote",
            "lost": "transport",
            "timeout": "timeout",
        }.get(failure, "protocol")
        assert error.value.__context__ is None and error.value.__cause__ is None
        assert "private" not in str(error.value)
        assert calls == ["SendMessage"] and not http.is_closed


@pytest.mark.asyncio
async def test_deadline_and_request_bound() -> None:
    calls = []

    async def handle(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.extensions["timeout"]["read"])
        await asyncio.Event().wait()
        raise AssertionError

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle), timeout=5) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http, timeout=0.05)
        with pytest.raises(A2AError) as too_large:
            await client.send_message("x" * 65536)
        assert not too_large.value.outcome_unknown
        assert too_large.value.reason == "request"
        with pytest.raises(A2AError, match="timed out") as error:
            await client.send_message("stock")
        assert error.value.outcome_unknown
        assert calls == [0.05]


@pytest.mark.asyncio
async def test_interrupted_call_does_not_cancel_peer_or_other_operation() -> None:
    started = asyncio.Event()
    calls = []

    async def handle(request: httpx2.Request) -> httpx2.Response:
        rpc = json.loads(request.content)
        calls.append(rpc["method"])
        if len(calls) == 1:
            started.set()
            await asyncio.Event().wait()
        return envelope(request, {"task": task("COMPLETED")})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http)
        pending = asyncio.create_task(client.send_message("long", context_id="first"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            other = await client.send_message("quick", context_id="c")
            assert isinstance(other, Task) and other.context_id == "c"
        finally:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        assert calls == ["SendMessage", "SendMessage"] and not http.is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["url", "version", "extension"])
async def test_card_refresh_before_continuation(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    calls = []
    clients = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.method)
        if request.method == "POST":
            return envelope(request, task())
        card = AgentCard()
        card.CopyFrom(CARD)
        if len(calls) > 1:
            if change == "url":
                card.supported_interfaces[0].url = "https://elsewhere.example"
            elif change == "version":
                card.supported_interfaces[0].protocol_version = "2.0"
            else:
                card.capabilities.extensions.add(uri="urn:example", required=True)
        return httpx2.Response(200, json=MessageToDict(card))

    constructor = httpx2.AsyncClient

    def create(**kwargs: Any) -> httpx2.AsyncClient:
        http = constructor(transport=httpx2.MockTransport(handle), **kwargs)
        clients.append(http)
        return http

    monkeypatch.setattr(httpx2, "AsyncClient", create)
    client = A2AClient(rpc_url=URL, card_url=URL + "/card")
    with pytest.raises(A2AError) as error:
        await client.continue_task("east", task_id="t")
    assert not error.value.outcome_unknown
    assert calls == ["GET", "POST", "GET"]
    assert all(c.is_closed for c in clients)


def test_configuration() -> None:
    with pytest.raises(ValueError):
        A2AClient(rpc_url=URL, card_url="https://other.example/card")
    with pytest.raises(ValueError):
        A2AClient(rpc_url="http://warehouse.example/rpc", card=CARD)
    with pytest.raises(ValueError):
        A2AClient(rpc_url=URL, card=CARD, card_url=URL)


@pytest.mark.asyncio
async def test_public_card_scope_and_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if request.method == "GET":
            return httpx2.Response(200, json=MessageToDict(CARD))
        return httpx2.Response(307, headers={"location": "https://other.example/"})

    constructor = httpx2.AsyncClient
    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        lambda **kwargs: constructor(transport=httpx2.MockTransport(handle), **kwargs),
    )
    async with constructor(
        transport=httpx2.MockTransport(handle), headers={"X-Demo": "rpc"}, follow_redirects=True
    ) as http:
        client = A2AClient(rpc_url=URL, card_url=URL + "/card", http_client=http)
        with pytest.raises(A2AError):
            await client.send_message("stock")
        assert [r.headers.get("X-Demo") for r in requests] == [None, "rpc"]
        assert not http.is_closed


@pytest.mark.asyncio
async def test_timeout_closes_stream_on_borrowed_client() -> None:
    # The response stalls after headers, so cleanup must run inside the expired deadline.
    closed = asyncio.Event()

    class Stalled(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"{"
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            await anyio.lowlevel.checkpoint()
            closed.set()

    def handle(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, stream=Stalled())

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http, timeout=0.05)
        with pytest.raises(A2AError, match="timed out") as error:
            await client.get_task("t")
        assert not error.value.outcome_unknown
        assert closed.is_set() and not http.is_closed


@pytest.mark.asyncio
async def test_blank_content_and_inherited_context_stop_before_send() -> None:
    calls = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        calls.append(json.loads(request.content)["method"])
        return envelope(request, {**task(), "contextId": " "})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http)
        with pytest.raises(ValueError):
            await client.send_message([Part(text="")])
        with pytest.raises(A2AError) as error:
            await client.continue_task("east", task_id="t")
        assert not error.value.outcome_unknown
        assert calls == ["GetTask"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cancel", [True, False], ids=["cancel-close-error", "deadline-stalled-close"]
)
async def test_cleanup_preserves_interruption(cancel: bool) -> None:
    started = asyncio.Event()

    class Stream(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"{"
            started.set()
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            if cancel:
                raise httpx2.CloseError("cleanup failed")
            await asyncio.Event().wait()

    transport = httpx2.MockTransport(lambda request: httpx2.Response(200, stream=Stream()))
    async with httpx2.AsyncClient(transport=transport) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http, timeout=5 if cancel else 0.05)
        pending = asyncio.create_task(client.send_message("stock"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            if cancel:
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            else:
                with pytest.raises(A2AError, match="timed out") as error:
                    await asyncio.wait_for(pending, 2)
                assert error.value.outcome_unknown
            assert not http.is_closed
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state", [None, 42, 6.5], ids=["expired-read", "unknown-state", "fractional-state"]
)
async def test_preflight_must_allow_dispatch(state: float | None) -> None:
    calls = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        calls.append(json.loads(request.content)["method"])
        data = task()
        if state is None:
            # Simulate synchronous preflight work that cannot yield to the timeout callback.
            time.sleep(0.06)
        else:
            data["status"]["state"] = state
        return envelope(request, data)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(
            rpc_url=URL, card=CARD, http_client=http, timeout=0.04 if state is None else 5
        )
        with pytest.raises(A2AError) as error:
            if state == 6.5:
                await client.continue_task("east", task_id="t")
            else:
                await client.cancel_task("t", context_id="c")
        assert not error.value.outcome_unknown
        assert calls == ["GetTask"]


@pytest.mark.asyncio
async def test_discovery_separates_card_and_rpc_credentials() -> None:
    calls = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        calls.append((request.url.path, request.headers["X-Role"]))
        if request.method == "GET":
            # Dual-version peers may serve a legacy card when the version is absent.
            if request.headers.get("A2A-Version") != "1.0":
                return httpx2.Response(200, json={"protocolVersion": "0.3.0", "url": URL})
            return httpx2.Response(200, json=MessageToDict(CARD))
        return envelope(request, task())

    transport = httpx2.MockTransport(handle)
    async with (
        httpx2.AsyncClient(transport=transport, headers={"X-Role": "reader"}) as cards,
        httpx2.AsyncClient(transport=transport, headers={"X-Role": "worker"}) as rpc,
    ):
        with pytest.raises(ValueError):
            A2AClient(rpc_url=URL, card_url=URL + "/card", http_client=rpc, card_http_client=rpc)
        with pytest.raises(ValueError):
            A2AClient(rpc_url=URL, card=CARD, card_http_client=cards)
        client = A2AClient(
            rpc_url=URL, card_url=URL + "/card", http_client=rpc, card_http_client=cards
        )
        discovered = await client.discover()
        assert discovered == CARD
        snapshot = A2AClient(rpc_url=URL, card=discovered, http_client=rpc)
        discovered.Clear()
        (await snapshot.discover()).Clear()
        assert await snapshot.discover() == CARD
        original = await client.get_task("t")
        assert await snapshot.refresh_task(original) == original
        assert calls == [
            ("/rpc/card", "reader"),
            ("/rpc/card", "reader"),
            ("/rpc", "worker"),
            ("/rpc", "worker"),
        ]
        assert not cards.is_closed and not rpc.is_closed


@pytest.mark.asyncio
async def test_refresh_checks_known_context_and_allows_missing_context() -> None:
    def handle(request: httpx2.Request) -> httpx2.Response:
        return envelope(request, task("COMPLETED"))

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http)
        refreshed = await client.refresh_task(Task(id="t"))
        assert refreshed.context_id == "c"
        with pytest.raises(A2AError) as error:
            await client.refresh_task(Task(id="t", context_id="other"))
        assert error.value.reason == "protocol" and not error.value.outcome_unknown


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, expected",
    [(401, "authorization"), (403, "authorization"), (503, "remote"), (302, "protocol")],
)
async def test_http_error_before_and_after_dispatch(status: int, expected: str) -> None:
    calls = []

    def deny(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.method)
        return httpx2.Response(status, text="private")

    async def check_status(response: httpx2.Response) -> None:
        response.raise_for_status()

    async with (
        httpx2.AsyncClient(
            transport=httpx2.MockTransport(deny), event_hooks={"response": [check_status]}
        ) as cards,
        httpx2.AsyncClient(transport=httpx2.MockTransport(deny)) as http,
    ):
        for client, dispatched in [
            (A2AClient(rpc_url=URL, card_url=URL + "/card", card_http_client=cards), False),
            (A2AClient(rpc_url=URL, card=CARD, http_client=http), True),
        ]:
            with pytest.raises(A2AError) as error:
                await client.send_message("stock")
            assert error.value.reason == expected
            assert error.value.outcome_unknown is dispatched
            assert "private" not in str(error.value)
            assert error.value.__context__ is None
    assert calls == ["GET", "POST"]
