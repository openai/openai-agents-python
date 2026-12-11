"""Synthetic HTTP peers exercise the public A2A boundary without external services."""

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from typing import Any

import pytest

from agents import Agent, Runner
from agents.decorators import tool
from agents.extensions.a2a import A2AClient, A2AError, A2AMessage, A2ATask
from agents.testing import ScriptedModel, assistant_message, function_call
from examples.tools.a2a import local_inventory, run_agent, stock_answer


def card(url: str) -> dict[str, Any]:
    return {
        "name": "synthetic",
        "description": "Synthetic peer",
        "version": "1",
        "capabilities": {},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [],
        "supportedInterfaces": [
            {"url": url, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
        ],
    }


class Peer:
    def __init__(self, fault: str = "") -> None:
        self.url = ""
        self.fault = fault
        self.task_state = "TASK_STATE_COMPLETED"
        self.requests: list[tuple[str, dict[str, str], Any]] = []
        self.started = Event()
        self.release = Event()

    def respond(self, path: str, body: Any) -> tuple[int, dict[str, str], bytes]:
        if self.fault == "redirect" or self.fault == "redirect-rpc" and path == "/rpc":
            return 307, {"Location": "/unexpected"}, b""
        if self.fault == "unauthorized":
            return 401, {}, b"private"
        if path == "/card":
            value = card(self.url + "/other" if self.fault == "foreign" else self.url)
            if self.fault == "tenant":
                value["supportedInterfaces"][0]["tenant"] = "other"
            if self.fault == "encoded":
                return 200, {"Content-Encoding": "gzip"}, b"private"
            if self.fault == "large":
                return 200, {}, b" " * 1_048_577
            return 200, {"Set-Cookie": "card-only=private"}, json.dumps(value).encode()
        method = body["method"]
        assert method in {"SendMessage", "GetTask", "CancelTask"}
        if self.fault == "continue-budget":
            # Each RPC fits the timeout alone, but together they exceed one deadline.
            self.release.wait(0.2)
        if self.fault in {"hold", "drop"} or (
            method == "SendMessage" and self.fault in {"continue-hold", "continue-drop"}
        ):
            self.started.set()
            if self.fault in {"hold", "continue-hold"}:
                self.release.wait(5)
            return 0, {}, b""
        if self.fault == "long-running" and method == "SendMessage":
            if not body["params"]["configuration"].get("returnImmediately", False):
                self.started.set()
                self.release.wait(5)
        task: dict[str, Any] = {
            "id": "task",
            "contextId": "context",
            "status": {"state": self.task_state},
            "metadata": {"private": "preserved"},
        }
        if self.fault == "long-running" or (
            method == "SendMessage" and body["params"]["configuration"].get("returnImmediately")
        ):
            task["status"]["state"] = "TASK_STATE_WORKING"
            self.task_state = "TASK_STATE_WORKING"
        if "no-context" in self.fault:
            task.pop("contextId")
            if self.fault.endswith("no-context-empty"):
                task["contextId"] = ""
        if self.fault == "malformed-context":
            task["contextId"] = 17
        if self.fault == "completed-no-context":
            task["status"]["state"] = "TASK_STATE_COMPLETED"
            task["artifacts"] = [{"artifactId": "answer", "parts": [{"text": "done"}]}]
        if self.fault.startswith("continue-") and method == "GetTask":
            task["status"]["state"] = "TASK_STATE_INPUT_REQUIRED"
            if self.fault == "continue-terminal":
                task["status"]["state"] = "TASK_STATE_COMPLETED"
            if self.fault == "continue-working":
                task["status"]["state"] = "TASK_STATE_WORKING"
            if self.fault == "continue-malformed-before":
                task["status"] = []
        if self.fault == "continue-wrong-task" or (
            self.fault == "continue-wrong-task-after" and method == "SendMessage"
        ):
            task["id"] = "other-task"
        if self.fault == "continue-wrong-context" or (
            self.fault == "continue-wrong-context-after" and method == "SendMessage"
        ):
            task["contextId"] = "other-context"
        if method == "SendMessage":
            expected: dict[str, Any] = {
                "message": {
                    "messageId": "outgoing",
                    "role": "ROLE_USER",
                    "parts": [{"text": "Ready?"}],
                },
                "configuration": {"acceptedOutputModes": ["text/plain"], "historyLength": 0},
            }
            if self.fault.startswith("continue-"):
                expected["message"]["taskId"] = "task"
                if "no-context" not in self.fault:
                    expected["message"]["contextId"] = "context"
            elif self.fault.startswith("follow-up"):
                expected["message"]["contextId"] = "context"
            if body["params"]["configuration"].get("returnImmediately") is True:
                expected["configuration"]["returnImmediately"] = True
            assert body["params"] == expected
            if self.fault == "follow-up-mismatch":
                task["contextId"] = "foreign"
            if self.fault == "follow-up-missing":
                task.pop("contextId")
            result: dict[str, Any] = {"task": task}
            if self.fault == "continue-malformed-after":
                task["status"] = {}
            if self.fault.startswith("continue-message"):
                result = {
                    "message": {
                        "messageId": "reply",
                        "role": "ROLE_AGENT",
                        "parts": [{"text": "yes"}],
                        "taskId": "task",
                        "contextId": (
                            "other-context" if self.fault.endswith("mismatch") else "context"
                        ),
                    }
                }
                if self.fault == "continue-message-wrong-task":
                    # Extra peer fields must not change which ID the message binds.
                    result["message"].update(status={}, id="task", taskId="other-task")
            if self.fault in {
                "message",
                "follow-up-message",
                "invalid-message",
                "missing-context",
                "bad-text",
                "overlap",
            }:
                result = {
                    "message": {
                        "messageId": "reply",
                        "role": "ROLE_AGENT",
                        "contextId": "context",
                        "parts": [{"text": "yes"}, {"data": {"count": 1}}],
                        "referenceTaskIds": ["earlier"],
                    }
                }
                if self.fault == "invalid-message":
                    result["message"]["role"] = "ROLE_USER"
                if self.fault == "missing-context":
                    del result["message"]["contextId"]
                if self.fault == "bad-text":
                    result["message"]["parts"] = [{"text": 42}]
                if self.fault == "overlap":
                    result["message"].update(id="extra", status={"state": "TASK_STATE_WORKING"})
        elif method == "CancelTask":
            assert body["params"] == {"id": "task"}
            task["status"] = {"state": "TASK_STATE_CANCELED"}
            if self.fault == "mismatch-on-cancel":
                task["contextId"] = "foreign"
            result = task
        else:
            assert body["params"] == {"id": "task", "historyLength": 0}
            if self.fault == "mismatch":
                task["contextId"] = "foreign"
            result = task
        envelope: dict[str, Any] = {"jsonrpc": "2.0", "id": body["id"], "result": result}
        if self.fault == "correlation":
            envelope["id"] = "wrong"
        if self.fault == "remote":
            envelope.pop("result")
            envelope["error"] = {"code": -32603, "message": "private"}
        if self.fault == "both":
            envelope["error"] = {"code": -32603, "message": "private"}
        if self.fault == "invalid-task":
            task["status"] = {}
        if self.fault == "null-context":
            task["contextId"] = None
        return 200, {}, json.dumps(envelope).encode()


@contextmanager
def peer(fault: str = "") -> Iterator[Peer]:
    remote = Peer(fault)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            self.handle_request(None)

        def do_POST(self) -> None:
            self.handle_request(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

        def handle_request(self, body: Any) -> None:
            remote.requests.append((self.path, dict(self.headers), body))
            status, headers, data = remote.respond(self.path, body)
            if not status:
                self.close_connection = True
                return
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                # Clients may disconnect after cancellation or a timeout.
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        remote.url = f"http://127.0.0.1:{server.server_port}/rpc"
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield remote
        finally:
            remote.release.set()
            server.shutdown()
            worker.join()


def client(remote: Peer, **kwargs: Any) -> A2AClient:
    return A2AClient(
        rpc_url=remote.url,
        card_url=remote.url.removesuffix("rpc") + "card",
        card_token_provider=lambda: "synthetic-card",
        rpc_token_provider=lambda: "synthetic-rpc",
        **kwargs,
    )


@pytest.mark.asyncio
async def test_discover_send_and_explicit_task_read() -> None:
    with peer() as remote:
        endpoint = client(remote)
        assert (await endpoint.discover())["name"] == "synthetic"
        task = await endpoint.send_message("Ready?", message_id="outgoing", return_immediately=True)
        assert isinstance(task, A2ATask)
        assert task["status"]["state"] == "TASK_STATE_WORKING"
        assert [body["method"] for _, _, body in remote.requests if body] == ["SendMessage"]
        updated = await endpoint.refresh_task(task)
        assert updated == task and updated is not task
        assert updated["metadata"] == {"private": "preserved"}
        assert [body["method"] for _, _, body in remote.requests if body] == [
            "SendMessage",
            "GetTask",
        ]
        for path, headers, _ in remote.requests:
            assert headers["A2A-Version"] == "1.0"
            assert headers["Authorization"] == (
                "Bearer synthetic-card" if path == "/card" else "Bearer synthetic-rpc"
            )
            assert "Cookie" not in headers


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["follow-up", "follow-up-message"])
async def test_new_turn_in_an_existing_context(fault: str) -> None:
    with peer(fault) as remote:
        result = await client(remote).send_message(
            "Ready?", message_id="outgoing", context_id="context"
        )
        assert result["contextId"] == "context"
        sent = remote.requests[-1][2]["params"]["message"]
        assert sent["contextId"] == "context"
        assert "taskId" not in sent


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["follow-up-mismatch", "follow-up-missing"])
async def test_new_turn_rejects_changed_or_missing_context(fault: str) -> None:
    with peer(fault) as remote:
        with pytest.raises(A2AError, match="protocol"):
            await client(remote).send_message("Ready?", message_id="outgoing", context_id="context")
        assert [body["method"] for _, _, body in remote.requests if body] == ["SendMessage"]


@pytest.mark.asyncio
async def test_message_with_extra_task_fields_is_still_a_message() -> None:
    with peer("overlap") as remote:
        message = await client(remote).send_message("Ready?", message_id="outgoing")
        assert isinstance(message, A2AMessage)
        assert message["id"] == "extra"
        assert message["parts"][0]["text"] == "yes"
        with pytest.raises(A2AError, match="request"):
            await client(remote).refresh_task(message)
        assert len(remote.requests) == 2


@pytest.mark.asyncio
async def test_numeric_patch_and_optional_extension_allow_dispatch() -> None:
    with peer() as remote:
        value = card(remote.url)
        value["supportedInterfaces"][0]["protocolVersion"] = "1.0.2"
        value["capabilities"]["extensions"] = [{"uri": "https://example.org/extra"}]
        endpoint = A2AClient(rpc_url=remote.url, card_json=json.dumps(value).encode())
        result = await endpoint.send_message("Ready?", message_id="outgoing")
        assert result["status"]["state"] == "TASK_STATE_COMPLETED"
        assert remote.requests[0][1]["A2A-Version"] == "1.0"


@pytest.mark.asyncio
@pytest.mark.parametrize("version, required", [("1.1", False), ("1.0.x", False), ("1.0", True)])
async def test_incompatible_card_blocks_dispatch(version: str, required: bool) -> None:
    with peer() as remote:
        value = card(remote.url)
        value["supportedInterfaces"][0]["protocolVersion"] = version
        value["capabilities"]["extensions"] = [
            {"uri": "https://example.org/extra", "required": required}
        ]
        endpoint = A2AClient(rpc_url=remote.url, card_json=json.dumps(value).encode())
        with pytest.raises(A2AError, match="protocol"):
            await endpoint.send_message("Ready?", message_id="outgoing")
        assert remote.requests == []


@pytest.mark.asyncio
async def test_admitted_peers_and_explicit_cancellation_after_restore() -> None:
    with peer() as first, peer("message") as second:
        # Only the two admitted registrations may supply a client.
        registry = {f"agent-{i}": f"https://unapproved-{i}.invalid/rpc" for i in range(500)}
        registry.update({"agent-12": first.url, "agent-431": second.url})
        approved = {first.url: first, second.url: second}
        admitted = {name: approved[url] for name, url in registry.items() if url in approved}
        assert set(admitted) == {"agent-12", "agent-431"}
        result = await client(admitted["agent-12"]).send_message(
            "Ready?", message_id="outgoing", return_immediately=True
        )
        record = json.dumps(["agent-12", result["id"], result["contextId"]])
        reply = await client(admitted["agent-431"]).send_message("Ready?", message_id="outgoing")
        assert reply["messageId"] == "reply"
        name, task_id, context_id = json.loads(record)
        restored = client(admitted[name])
        canceled = await restored.cancel_task(task_id=task_id, context_id=context_id)
        assert canceled["status"]["state"] == "TASK_STATE_CANCELED"
        assert [b["method"] for _, _, b in first.requests if b] == [
            "SendMessage",
            "GetTask",
            "CancelTask",
        ]
        assert [b["method"] for _, _, b in second.requests if b] == ["SendMessage"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault, attempts", [("mismatch", 0), ("mismatch-on-cancel", 1)])
async def test_cancellation_checks_context_before_and_after_dispatch(
    fault: str, attempts: int
) -> None:
    with peer(fault) as remote:
        with pytest.raises(A2AError, match="protocol"):
            await client(remote).cancel_task(task_id="task", context_id="context")
        assert (
            sum(1 for _, _, b in remote.requests if b and b["method"] == "CancelTask") == attempts
        )


@pytest.mark.asyncio
async def test_direct_message_preserves_peer_fields() -> None:
    with peer("message") as remote:
        message = await client(remote).send_message("Ready?", message_id="outgoing")
        assert isinstance(message, A2AMessage)
        assert message["parts"] == [{"text": "yes"}, {"data": {"count": 1}}]
        assert message["referenceTaskIds"] == ["earlier"]
        with pytest.raises(A2AError, match="request"):
            await client(remote).refresh_task(message)
        assert len(remote.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["mismatch", "invalid-task"])
async def test_task_identity_and_status(fault: str) -> None:
    with peer(fault) as remote:
        with pytest.raises(A2AError, match="protocol"):
            await client(remote).get_task(task_id="task", context_id="context")
        assert len(remote.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "reason", "requests"),
    [
        ("redirect", "remote", 1),
        ("redirect-rpc", "remote", 2),
        ("foreign", "protocol", 1),
        ("tenant", "protocol", 1),
        ("encoded", "protocol", 1),
        ("large", "protocol", 1),
        ("correlation", "protocol", 2),
        ("both", "protocol", 2),
        ("invalid-message", "protocol", 2),
        ("missing-context", "protocol", 2),
        ("bad-text", "protocol", 2),
        ("null-context", "protocol", 2),
        ("remote", "remote", 2),
        ("unauthorized", "authorization", 1),
    ],
)
async def test_untrusted_peer_cannot_reroute_or_expose_errors(
    fault: str, reason: str, requests: int
) -> None:
    with peer(fault) as remote:
        with pytest.raises(A2AError) as error:
            await client(remote).send_message("Ready?", message_id="outgoing")
        assert error.value.reason == reason
        assert str(error.value) == f"A2A {reason} error"
        assert error.value.__cause__ is None and error.value.__context__ is None
        assert len(remote.requests) == requests
        assert all(path != "/unexpected" for path, _, _ in remote.requests)


@pytest.mark.asyncio
async def test_cancel_and_timeout_never_retry_or_cancel_remote_task() -> None:
    with peer("hold") as remote:
        endpoint = client(remote)
        operation = asyncio.create_task(endpoint.send_message("Ready?", message_id="outgoing"))
        try:
            assert await asyncio.to_thread(remote.started.wait, 3)
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await operation
            assert [body["method"] for _, _, body in remote.requests if body] == ["SendMessage"]
        finally:
            operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)
            remote.release.set()
    with peer("hold") as remote:
        with pytest.raises(A2AError, match="timeout"):
            await client(remote, timeout=0.1).send_message("Ready?", message_id="outgoing")
        assert [body["method"] for _, _, body in remote.requests if body] == ["SendMessage"]


@pytest.mark.asyncio
async def test_lost_reply_does_not_replay_send() -> None:
    with peer("drop") as remote:
        with pytest.raises(A2AError, match="transport"):
            await client(remote).send_message("Ready?", message_id="outgoing")
        assert [body["method"] for _, _, body in remote.requests if body] == ["SendMessage"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["continue-task", "continue-message"])
async def test_continue_input_required_task(fault: str) -> None:
    with peer(fault) as remote:
        result = await client(remote).continue_task(
            "Ready?",
            message_id="outgoing",
            task_id="task",
            context_id="context",
            return_immediately=True,
        )
        assert result["contextId"] == "context"
        if fault == "continue-task":
            assert result["id"] == "task"
            assert result["status"]["state"] == "TASK_STATE_WORKING"
            assert result["metadata"] == {"private": "preserved"}
        else:
            assert result["taskId"] == "task"
            assert result["parts"] == [{"text": "yes"}]
        assert [path for path, _, _ in remote.requests] == ["/card", "/rpc", "/card", "/rpc"]
        assert [body["method"] for _, _, body in remote.requests if body] == [
            "GetTask",
            "SendMessage",
        ]
        for path, headers, _ in remote.requests:
            assert headers["A2A-Version"] == "1.0"
            assert headers["Authorization"] == (
                "Bearer synthetic-card" if path == "/card" else "Bearer synthetic-rpc"
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault, sent",
    [
        ("continue-wrong-task", False),
        ("continue-wrong-context", False),
        ("continue-terminal", False),
        ("continue-working", False),
        ("continue-malformed-before", False),
        ("continue-wrong-task-after", True),
        ("continue-wrong-context-after", True),
        ("continue-malformed-after", True),
        ("continue-message-mismatch", True),
        ("continue-message-wrong-task", True),
    ],
)
async def test_continuation_rejects_invalid_peer_data_without_replay(
    fault: str, sent: bool
) -> None:
    with peer(fault) as remote:
        with pytest.raises(A2AError, match="protocol") as error:
            await client(remote).continue_task(
                "Ready?", message_id="outgoing", task_id="task", context_id="context"
            )
        assert error.value.__context__ is None and error.value.__cause__ is None
        assert [body["method"] for _, _, body in remote.requests if body] == (
            ["GetTask", "SendMessage"] if sent else ["GetTask"]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault, reason", [("continue-drop", "transport"), ("continue-hold", "timeout")]
)
async def test_uncertain_continuation_never_replays(fault: str, reason: str) -> None:
    with peer(fault) as remote:
        with pytest.raises(A2AError, match=reason):
            await client(remote, timeout=0.2).continue_task(
                "Ready?", message_id="outgoing", task_id="task", context_id="context"
            )
        assert [body["method"] for _, _, body in remote.requests if body] == [
            "GetTask",
            "SendMessage",
        ]


@pytest.mark.asyncio
async def test_continuation_shares_one_deadline() -> None:
    with peer("continue-budget") as remote:
        with pytest.raises(A2AError, match="timeout"):
            await client(remote, timeout=0.35).continue_task(
                "Ready?", message_id="outgoing", task_id="task", context_id="context"
            )
        assert [body["method"] for _, _, body in remote.requests if body] == [
            "GetTask",
            "SendMessage",
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["text", "message_id", "task_id", "context_id"])
async def test_continuation_rejects_empty_input_locally(field: str) -> None:
    with peer() as remote:
        values: dict[str, Any] = {
            "text": "Ready?",
            "message_id": "outgoing",
            "task_id": "task",
            "context_id": "context",
        }
        values[field] = ""
        with pytest.raises(A2AError, match="request"):
            await client(remote).continue_task(**values)
        assert remote.requests == []


@pytest.mark.asyncio
async def test_continuation_does_not_send_after_preflight_disconnect() -> None:
    with peer("drop") as remote:
        with pytest.raises(A2AError, match="transport"):
            await client(remote).continue_task(
                "Ready?", message_id="outgoing", task_id="task", context_id="context"
            )
        assert [body["method"] for _, _, body in remote.requests if body] == ["GetTask"]


@pytest.mark.asyncio
async def test_stored_card_and_local_validation() -> None:
    with peer() as remote:
        endpoint = A2AClient(rpc_url=remote.url, card_json=json.dumps(card(remote.url)).encode())
        with pytest.raises(A2AError, match="request"):
            await endpoint.send_message("é" * 40000, message_id="outgoing")
        assert remote.requests == []
        assert (await endpoint.discover())["name"] == "synthetic"
        assert remote.requests == []
        await endpoint.send_message("Ready?", message_id="outgoing")
        assert len(remote.requests) == 1
    with pytest.raises(ValueError):
        A2AClient(rpc_url="http://example.org/rpc", card_json=b"{}")
    with pytest.raises(ValueError):
        A2AClient(rpc_url="https://example.org/rpc", card_url="https://foreign.example/card")


@pytest.mark.asyncio
async def test_failed_grant_has_no_dependency_exception() -> None:
    def deny() -> str:
        raise PermissionError("private")

    with peer() as remote:
        endpoint = A2AClient(
            rpc_url=remote.url,
            card_json=json.dumps(card(remote.url)).encode(),
            rpc_token_provider=deny,
        )
        with pytest.raises(A2AError, match="authorization") as error:
            await endpoint.send_message("Ready?", message_id="outgoing")
        assert error.value.__context__ is None and error.value.__cause__ is None
        assert remote.requests == []


@pytest.mark.asyncio
async def test_runner_calls_approved_peer_through_a_function_tool() -> None:
    with peer("message") as remote:
        endpoint = client(remote)

        @tool(needs_approval=True, failure_error_function=None)
        async def ask_peer(question: str) -> str:
            """Ask the application-approved peer a question."""
            message = await endpoint.send_message(question, message_id="outgoing")
            text = message["parts"][0]["text"]
            assert isinstance(text, str)
            return text

        model = ScriptedModel(
            [
                [function_call("ask_peer", {"question": "Ready?"}, call_id="call_1")],
                [assistant_message("Finished.")],
            ]
        )
        agent = Agent(name="Caller", model=model, tools=[ask_peer])
        assert set(ask_peer.params_json_schema["properties"]) == {"question"}

        paused = await Runner.run(agent, "Ask the peer.")
        assert [item.tool_name for item in paused.interruptions] == ["ask_peer"]
        assert remote.requests == []

        state = paused.to_state()
        state.approve(paused.interruptions[0])
        result = await Runner.run(agent, state)
        model.assert_complete()
        assert result.final_output == "Finished."
        assert model.last_call is not None
        output = next(
            item for item in model.last_call.input if item.get("type") == "function_call_output"
        )
        assert output["call_id"] == "call_1"
        assert output["output"] == "yes"
        assert [path for path, _, _ in remote.requests] == ["/card", "/rpc"]


@pytest.mark.asyncio
async def test_runner_propagates_an_uncertain_send_to_the_application() -> None:
    with peer("drop") as remote:
        endpoint = client(remote)

        @tool(failure_error_function=None)
        async def ask_peer(question: str) -> str:
            """Ask the application-approved peer a question."""
            message = await endpoint.send_message(question, message_id="outgoing")
            text = message["parts"][0]["text"]
            assert isinstance(text, str)
            return text

        model = ScriptedModel(
            [[function_call("ask_peer", {"question": "Ready?"}, call_id="call_1")]]
        )
        agent = Agent(name="Caller", model=model, tools=[ask_peer])
        with pytest.raises(A2AError) as error:
            await Runner.run(agent, "Ask the peer.")
        assert error.value.reason == "transport"
        model.assert_complete()
        assert [body["method"] for _, _, body in remote.requests if body] == ["SendMessage"]


@pytest.mark.asyncio
async def test_immediate_send_returns_manageable_long_running_task() -> None:
    with peer("long-running") as remote:
        endpoint = client(remote, timeout=0.2)
        with pytest.raises(A2AError, match="timeout"):
            await endpoint.send_message("Ready?", message_id="outgoing")
        assert remote.started.is_set()
        task = await endpoint.send_message("Ready?", message_id="outgoing", return_immediately=True)
        assert task["status"]["state"] == "TASK_STATE_WORKING"
        assert (await endpoint.refresh_task(task))["id"] == "task"
        assert (await endpoint.cancel_task(task_id="task", context_id="context"))["status"][
            "state"
        ] == "TASK_STATE_CANCELED"


@pytest.mark.asyncio
async def test_completed_task_without_context_preserves_artifacts() -> None:
    with peer("completed-no-context") as remote:
        task = await client(remote).send_message("Ready?", message_id="outgoing")
        assert isinstance(task, A2ATask)
        assert task["status"]["state"] == "TASK_STATE_COMPLETED"
        assert "contextId" not in task
        assert task["artifacts"] == [{"artifactId": "answer", "parts": [{"text": "done"}]}]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["no-context", "no-context-empty"])
async def test_task_helpers_without_context(fault: str) -> None:
    with peer(fault) as remote:
        endpoint = client(remote)
        task = await endpoint.send_message("Ready?", message_id="outgoing")
        assert await endpoint.refresh_task(task) == task
        assert await endpoint.get_task(task_id="task") == task
        canceled = await endpoint.cancel_task(task_id="task")
        assert not canceled.get("contextId")
        assert canceled["status"]["state"] == "TASK_STATE_CANCELED"


@pytest.mark.asyncio
@pytest.mark.parametrize("context_id", [None, "context"])
async def test_immediate_continuation_with_optional_context(context_id: str | None) -> None:
    fault = "continue-no-context" if context_id is None else "continue-task"
    with peer(fault) as remote:
        result = await client(remote).continue_task(
            "Ready?",
            message_id="outgoing",
            task_id="task",
            context_id=context_id,
            return_immediately=True,
        )
        assert result["id"] == "task"
        assert result["status"]["state"] == "TASK_STATE_WORKING"
        assert result.get("contextId") == context_id


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["cancel_task", "continue_task"])
async def test_task_preflight_retains_discovered_context(operation: str) -> None:
    fault = "mismatch-on-cancel" if operation == "cancel_task" else "continue-wrong-context-after"
    with peer(fault) as remote:
        endpoint = client(remote)
        with pytest.raises(A2AError, match="protocol"):
            if operation == "cancel_task":
                await endpoint.cancel_task(task_id="task")
            else:
                await endpoint.continue_task("Ready?", message_id="outgoing", task_id="task")
        assert [b["method"] for _, _, b in remote.requests if b] == [
            "GetTask",
            "CancelTask" if operation == "cancel_task" else "SendMessage",
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["get_task", "cancel_task", "continue_task"])
async def test_known_context_cannot_disappear(operation: str) -> None:
    with peer("continue-no-context") as remote:
        endpoint = client(remote)
        with pytest.raises(A2AError, match="protocol"):
            if operation == "continue_task":
                await endpoint.continue_task(
                    "Ready?", message_id="outgoing", task_id="task", context_id="context"
                )
            else:
                await getattr(endpoint, operation)(task_id="task", context_id="context")
        assert [b["method"] for _, _, b in remote.requests if b] == ["GetTask"]


@pytest.mark.asyncio
async def test_malformed_optional_fields_still_fail() -> None:
    with peer("malformed-context") as remote:
        with pytest.raises(A2AError, match="protocol"):
            await client(remote).send_message("Ready?", message_id="outgoing")
    with peer() as remote:
        with pytest.raises(A2AError, match="request"):
            await client(remote).send_message(
                "Ready?",
                message_id="outgoing",
                return_immediately="true",  # type: ignore[arg-type]
            )
        assert remote.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["continue-no-context", "continue-no-context-empty"])
async def test_blocking_continuation_omits_unknown_context(fault: str) -> None:
    with peer(fault) as remote:
        task = await client(remote).continue_task("Ready?", message_id="outgoing", task_id="task")
        assert isinstance(task, A2ATask)
        assert task["status"]["state"] == "TASK_STATE_COMPLETED"
        assert not task.get("contextId")
        sent = remote.requests[-1][2]["params"]["message"]
        assert "contextId" not in sent and sent["taskId"] == "task"


@pytest.mark.asyncio
async def test_agent_returns_pending_work_to_the_application() -> None:
    with local_inventory() as origin:
        inventory = A2AClient(
            rpc_url=f"{origin}/a2a",
            card_url=f"{origin}/.well-known/agent-card.json",
        )
        answer, pending = await run_agent(inventory, background=True)
        assert answer == "The inventory request is pending."
        (task,) = pending
        assert task["status"]["state"] == "TASK_STATE_WORKING"
        assert task["id"] not in answer
        current = await inventory.refresh_task(task)
        assert current["status"]["state"] == "TASK_STATE_COMPLETED"
        assert stock_answer(current) == "7 blue mugs are available."
