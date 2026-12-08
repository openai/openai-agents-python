"""Project one local turn onto a stored Responses conversation."""

from __future__ import annotations

import json
from typing import Any

from openai_agents.codex.errors import RunError

_MAX_REQUEST_BYTES = 16 * 1024 * 1024


class RemoteHistory:
    """A per-run cursor. Only a completed parent response can advance it."""

    def __init__(
        self, previous_response_id: str | None, server_conversation_id: str | None
    ) -> None:
        if previous_response_id is not None and server_conversation_id is not None:
            raise ValueError("Pass either previous_response_id or server_conversation_id")
        value = previous_response_id if previous_response_id is not None else server_conversation_id
        if isinstance(value, str) and len(value) > _MAX_REQUEST_BYTES:
            raise ValueError("The OpenAI history ID exceeds the 16 MiB model request limit.")
        if value is not None and (
            not isinstance(value, str) or not value.strip() or value != value.strip()
        ):
            raise ValueError("Expected a nonempty OpenAI response or conversation ID")
        self.previous = previous_response_id
        self.conversation = server_conversation_id
        self._pending: str | None = None
        self._sent: list[str] = []
        self._dispatched: set[str] = set()

    def reserve_call(self, call_id: str) -> None:
        # A tool may start before the provider finishes streaming the response.
        if call_id in self._dispatched:
            raise RunError(
                "Duplicate OpenAI tool call ID. Check stored items before retrying.",
                code="duplicate_tool_call",
            )
        self._dispatched.add(call_id)

    def prepare(self, body: dict[str, Any], generation: str | None) -> None:
        # A lost reply may already have appended to a conversation. Never replay it.
        receipt = body["client_metadata"].pop("agents_sdk_completion", None)
        if not generation or generation == self._pending or bool(receipt) != bool(self._pending):
            raise ValueError("Cannot confirm the previous OpenAI response")
        if any(tool.get("type") != "function" or tool.get("namespace") for tool in body["tools"]):
            raise ValueError("OpenAI history supports only direct function tools")
        items = body["input"]
        ids = [item.get("id") for item in items]
        if not all(ids) or ids[: len(self._sent)] != self._sent:
            raise ValueError("Cannot continue a rewritten OpenAI conversation")
        if receipt is not None:
            completed = json.loads(receipt)
            if completed["generation"] != self._pending or not completed["response_id"]:
                raise ValueError("Unmatched OpenAI response")
            expected = set(completed["calls"])
            # Responses already stored the model output, including calls. Only their
            # results are new. Never identify an item by matching user-visible text.
            delta = items[len(self._sent) :]
            outputs = [item for item in delta if item["type"] == "function_call_output"]
            calls = [item for item in delta if item["type"] == "function_call"]
            # Core can also produce results without invoking a Python callback,
            # for example when it rejects a malformed call.
            prior = {
                item["call_id"]
                for item in items[: len(self._sent)]
                if item["type"] == "function_call_output"
            }
            if (
                not expected
                or not expected.isdisjoint(prior)
                or len(outputs) != len(expected)
                or len(calls) != len(expected)
                or {item["call_id"] for item in calls} != expected
                or {item["call_id"] for item in outputs} != expected
                or any(
                    item["type"] not in ("function_call", "function_call_output", "reasoning")
                    and not (item["type"] == "message" and item.get("role") == "assistant")
                    for item in delta
                )
            ):
                raise ValueError("Cannot match stored calls to local tool results")
            if self.conversation is None:
                self.previous = completed["response_id"]
            body["input"] = outputs
        self._sent = ids
        self._pending = generation
        body["store"] = True
        if self.conversation is not None:
            body["conversation"] = self.conversation
        elif self.previous is not None:
            body["previous_response_id"] = self.previous
