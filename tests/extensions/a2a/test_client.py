import asyncio
import json
import time
from collections.abc import AsyncIterator, Iterator
from traceback import walk_tb
from typing import Any

import anyio
import httpx2
import pytest
from a2a.types import (
    AgentCard,
    AgentInterface,
    CancelTaskRequest,
    GetTaskRequest,
    Message,
    Part,
    SendMessageRequest,
    Task,
    TaskState,
)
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
    "fields",
    [
        pytest.param(
            {"supportedInterfaces": [*MessageToDict(CARD)["supportedInterfaces"], []]},
            id="after-matching-interface",
        ),
        pytest.param({"skills": [{}, []]}, id="skill"),
        pytest.param({"signatures": ["private"]}, id="signature"),
        pytest.param({"capabilities": {"extensions": [[]]}}, id="extension"),
        pytest.param({"security_schemes": {"auth": []}}, id="security-scheme"),
        pytest.param({"securityRequirements": [{"schemes": {"auth": ""}}]}, id="scheme-scopes"),
        pytest.param({"skills": [{"security_requirements": [[]]}]}, id="skill-requirement"),
    ],
)
async def test_malformed_card_entries_stop_dispatch(fields: dict[str, Any]) -> None:
    calls = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.method)
        if request.method == "GET":
            return httpx2.Response(200, json={**MessageToDict(CARD), **fields})
        return envelope(request, {"task": task()})

    transport = httpx2.MockTransport(handle)
    async with (
        httpx2.AsyncClient(transport=transport) as cards,
        httpx2.AsyncClient(transport=transport) as rpc,
    ):
        client = A2AClient(
            rpc_url=URL, card_url=URL + "/card", card_http_client=cards, http_client=rpc
        )
        with pytest.raises(A2AError) as error:
            await client.send_message("stock")
        assert error.value.reason == "protocol" and not error.value.outcome_unknown
        assert error.value.__context__ is None and "private" not in str(error.value)
        assert calls == ["GET"]


@pytest.mark.asyncio
async def test_discovery_preserves_compact_skills_and_security_requirements() -> None:
    card = MessageToDict(CARD)
    card["skills"] = [
        {},
        {"id": "stock", "security_requirements": [{"schemes": {"auth": {"list": ["read"]}}}]},
        {"name": None, "futureField": [0]},
    ]

    def handle(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=card)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card_url=URL + "/card", card_http_client=http)
        result = await client.discover()
        assert [skill.id for skill in result.skills] == ["", "stock", ""]
        assert list(result.skills[1].security_requirements[0].schemes["auth"].list) == ["read"]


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
@pytest.mark.parametrize(
    "content, options",
    [
        pytest.param("\x00" * 65536 + "🐍", {}, id="text"),
        pytest.param("🐍" * 16384, {}, id="utf-8"),
        pytest.param("\x00" * 12000, {}, id="json-escaping"),
        pytest.param([Part(raw=b"x" * 1024)] * 64, {}, id="parts"),
        pytest.param([Part(text="ok", metadata={"nested": ["x" * 1024] * 64})], {}, id="metadata"),
        pytest.param("ok", {"accepted_output_modes": ["x" * 1024] * 64}, id="modes"),
        pytest.param("x" * 32768, {"message_id": "y" * 32768}, id="message-id"),
    ],
)
async def test_oversized_continuation_stops_before_preflight(
    content: str | list[Part], options: dict[str, Any]
) -> None:
    calls = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        calls.append(json.loads(request.content)["method"])
        return envelope(request, task())

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http)
        with pytest.raises(A2AError, match="exceeds 64 KiB") as error:
            await client.continue_task(content, task_id="t", **options)
        assert error.value.reason == "request" and not error.value.outcome_unknown
        assert error.value.__context__ is None
        assert calls == []


@pytest.mark.asyncio
async def test_continuation_size_before_discovery_and_after_context_inheritance() -> None:
    calls = []
    sizes = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            calls.append("card")
            return httpx2.Response(200, json=MessageToDict(CARD))
        method = json.loads(request.content)["method"]
        calls.append(method)
        if method == "GetTask":
            return envelope(request, task())
        sizes.append(len(request.content))
        return envelope(request, {"task": task()})

    async with (
        httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http,
        httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as card_http,
    ):
        client = A2AClient(
            rpc_url=URL, card_url=URL + "/card", http_client=http, card_http_client=card_http
        )
        await client.continue_task("🐍", task_id="t", context_id="c")
        exact = "🐍" + "x" * (65536 - sizes[0])
        calls.clear()
        await client.continue_task(exact, task_id="t", context_id="c")
        assert sizes[-1] == 65536
        assert calls == ["card", "GetTask", "card", "SendMessage"]

        for context_id, expected in (("c", []), (None, ["card", "GetTask"])):
            calls.clear()
            with pytest.raises(A2AError, match="exceeds 64 KiB") as error:
                await client.continue_task(exact + "x", task_id="t", context_id=context_id)
            assert error.value.reason == "request" and not error.value.outcome_unknown
            assert calls == expected


@pytest.mark.asyncio
async def test_send_snapshots_each_part_before_advancing_the_sequence() -> None:
    class ReusedPart(list[Part]):
        visits = 0

        def __iter__(self) -> Iterator[Part]:
            current = Part()
            for part in super().__iter__():
                self.visits += 1
                current.text = part.text
                yield current

    sent = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        sent.extend(json.loads(request.content)["params"]["message"]["parts"])
        return envelope(request, {"task": task()})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http)
        await client.send_message(ReusedPart([Part(text="one"), Part(text="two")]))
        oversized = ReusedPart([Part(text=" " * 65536)] * 3 + [Part(text="ok")])
        with pytest.raises(A2AError, match="exceeds 64 KiB"):
            await client.send_message(oversized)
        assert oversized.visits == 1
        with pytest.raises(ValueError, match="nonempty message content") as error:
            await client.send_message(ReusedPart([Part(text=" " * 65537)]))
        # A saved validation error must not hold the extra Part generated during iteration.
        assert not any(isinstance(item, Part) for item in _client_locals(error.value))
        assert sent == [{"text": "one"}, {"text": "two"}]


def _client_locals(error: BaseException) -> Iterator[Any]:
    # A caller may retain the error, including every local variable on the traceback.
    for frame, _ in walk_tb(error.__traceback__):
        if frame.f_globals["__name__"] == A2AClient.__module__:
            yield from frame.f_locals.values()


@pytest.mark.asyncio
async def test_saved_errors_release_the_copied_request() -> None:
    stopped = asyncio.CancelledError()

    class InterruptedParts(list[Part]):
        def __iter__(self) -> Iterator[Part]:
            yield from super().__iter__()
            raise stopped

    calls = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return envelope(request, task())

    value = Value()
    value.list_value.values.add().struct_value.SetInParent()
    value.list_value.values.add().list_value.extend([1, 2])
    first = Part(data=value)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http)
        with pytest.raises(ValueError, match="nonempty message content") as invalid:
            await client.send_message([first, Part()])
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await client.continue_task(InterruptedParts([first]), task_id="t")
        with pytest.raises(A2AError, match="exceeds 64 KiB") as early:
            await client.send_message([first, Part(text="x" * 65537)])
        with pytest.raises(A2AError, match="exceeds 64 KiB") as encoded:
            await client.send_message([first, Part(text="\x00" * 12000)])
        with pytest.raises(A2AError, match="exceeds 64 KiB") as text:
            await client.send_message("🐍" * 65536)
        assert cancelled.value is stopped
        assert not calls
        assert first.data == value
        for error in (invalid.value, cancelled.value, early.value, encoded.value, text.value):
            assert not any(
                isinstance(item, (Message, SendMessageRequest)) for item in _client_locals(error)
            )
        assert not any(
            isinstance(item, list) and item and isinstance(item[0], Part)
            for item in _client_locals(text.value)
        )
        for bad_task in (Task(id=" " * 65537), Task(id="t", context_id=" " * 65537)):
            with pytest.raises(ValueError, match="nonempty identifier") as blank:
                await client.refresh_task(bad_task)
            assert not any(
                isinstance(item, str) and len(item) > 65536 for item in _client_locals(blank.value)
            )
        assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "methods"),
    [
        ("send", ["SendMessage"]),
        ("read", ["GetTask"]),
        ("preflight", ["GetTask"]),
        ("continue", ["GetTask", "SendMessage"]),
        ("refresh", ["GetTask"]),
        ("cancel", ["CancelTask"]),
    ],
)
async def test_transport_cancellation_releases_copies(operation: str, methods: list[str]) -> None:
    calls = []
    started = asyncio.Event()

    async def handle(request: httpx2.Request) -> httpx2.Response:
        calls.append(json.loads(request.content)["method"])
        if operation == "continue" and len(calls) == 1:
            return envelope(request, task())
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("The client should propagate cancellation")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http)
        if operation == "send":
            call = client.send_message("stock")
        elif operation == "read":
            call = client.get_task("t")
        elif operation == "refresh":
            call = client.refresh_task(Task(id="🐍" * 16000, context_id="x" * 65537))
        elif operation == "cancel":
            call = client.cancel_task("t")
        else:
            assert operation in ("preflight", "continue")
            call = client.continue_task("stock", task_id="t")
        pending = asyncio.create_task(call)
        try:
            await asyncio.wait_for(started.wait(), 2)
        finally:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await pending
        assert calls == methods and not http.is_closed
        for item in _client_locals(cancelled.value):
            assert not isinstance(
                item, (Message, SendMessageRequest, CancelTaskRequest, GetTaskRequest)
            )
            assert not (isinstance(item, str) and len(item) >= 16000)
            if operation == "continue":
                assert not isinstance(item, Task)


@pytest.mark.asyncio
async def test_send_checks_the_parts_yielded_when_a_sequence_changes_size() -> None:
    class ShrinkingParts(list[Part]):
        def __iter__(self) -> Iterator[Part]:
            del self[1:]
            return super().__iter__()

    class GrowingParts(list[Part]):
        def __iter__(self) -> Iterator[Part]:
            if len(self) == 1:
                self.append(Part(text="ok"))
            return super().__iter__()

    sent = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        rpc = json.loads(request.content)
        if rpc["method"] == "GetTask":
            return envelope(request, task())
        sent.append(rpc["params"]["message"]["parts"])
        return envelope(request, {"task": task()})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http)
        with pytest.raises(ValueError, match="nonempty message content"):
            await client.send_message(ShrinkingParts([Part(text=" "), Part(text="ok")]))
        await client.continue_task(ShrinkingParts([Part(text="ok")] * 16384), task_id="t")
        await client.send_message(GrowingParts([Part(text=" ")]))
        assert sent == [[{"text": "ok"}], [{"text": " "}, {"text": "ok"}]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(Part(text="x" * 65537), id="text"),
        pytest.param(Part(raw=b"x" * 65537), id="raw"),
        pytest.param(Part(text="ok", filename="x" * 65537), id="filename"),
        pytest.param(Part(text="ok", media_type="x" * 65537), id="media-type"),
        pytest.param(Part(text="ok", metadata={"x" * 65537: True}), id="key"),
        pytest.param(Part(text="ok", metadata={"nested": ["x" * 65537]}), id="nested-value"),
        pytest.param(Task(id="x" * 65537), id="task-id"),
        pytest.param(Task(id="🐍" * 16384), id="encoded-task-id"),
        pytest.param(AgentCard(default_output_modes=["x" * 65537]), id="output-mode"),
    ],
)
async def test_oversized_protobuf_fields_are_released_on_error(
    value: Part | Task | AgentCard,
) -> None:
    calls = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return envelope(request, task())

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http)
        with pytest.raises(A2AError, match="exceeds 64 KiB") as error:
            if isinstance(value, Task):
                await client.refresh_task(value)
            elif isinstance(value, AgentCard):
                await client.send_message("ok", accepted_output_modes=value.default_output_modes)
            else:
                await client.send_message([value])
        assert calls == []
        assert error.value.reason == "request" and not error.value.outcome_unknown
        assert error.value.__context__ is None and error.value.__cause__ is None
        # Saving the exception must not keep a second copy of a large protobuf scalar alive.
        assert not any(
            isinstance(item, (str, bytes)) and len(item) >= 16384
            for item in _client_locals(error.value)
        )


@pytest.mark.asyncio
async def test_nested_part_omits_unknown_binary_fields_without_changing_input() -> None:
    sent = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        sent.extend(json.loads(request.content)["params"]["message"]["parts"])
        return envelope(request, {"task": task()})

    data = {"sites": [{"name": "east", "tags": []}, None, {}, False]}
    part = Part(metadata={"priority": 1})
    part.data.struct_value.update(data)
    # Field 100 carries 65,536 bytes that have no representation in the JSON request.
    unknown = b"\xa2\x06\x80\x80\x04" + b"x" * 65536
    part.MergeFromString(unknown)
    part.data.struct_value.fields["sites"].MergeFromString(unknown)
    original = part.SerializeToString(deterministic=True)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http)
        await client.send_message([part])
    assert sent == [{"data": data, "metadata": {"priority": 1}}]
    assert part.SerializeToString(deterministic=True) == original


@pytest.mark.asyncio
async def test_request_limit_uses_serialized_json_bytes() -> None:
    bodies = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        bodies.append(request.content)
        return envelope(request, {"task": task()})

    # The protobuf representation of these numbers is larger than the JSON request.
    value = Value()
    value.list_value.extend([0] * 10000)
    assert value.ByteSize() > 65536
    parts = [Part(data=value), Part(text="\x00🐍")]
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
        client = A2AClient(rpc_url=URL, card=CARD, http_client=http)
        await client.send_message(parts)
        parts[1].text += "x" * (65536 - len(bodies[0]))
        await client.send_message(parts)
        assert len(bodies[1]) == 65536
        assert json.loads(bodies[1])["params"]["message"]["parts"] == [
            {"data": [0] * 10000},
            {"text": parts[1].text},
        ]
        parts[1].text += "x"
        with pytest.raises(A2AError, match="exceeds 64 KiB"):
            await client.send_message(parts)
        assert len(bodies) == 2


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
@pytest.mark.parametrize("change", ["url", "version", "extension", "malformed-skill"])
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
            elif change == "malformed-skill":
                return httpx2.Response(200, json={**MessageToDict(card), "skills": [[]]})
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
    assert error.value.reason == "protocol" and not error.value.outcome_unknown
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
