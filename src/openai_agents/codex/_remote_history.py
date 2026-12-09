"""Project one local turn onto a stored Responses conversation."""

from __future__ import annotations

import json
from typing import Any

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

    @staticmethod
    def validate_edits(original: list[dict[str, Any]], edited: list[dict[str, Any]]) -> None:
        """Only trusted text messages can accompany the verified input, in its original order."""
        position = 0
        for item in edited:
            if position < len(original) and item == original[position]:
                position += 1
            elif not (
                isinstance(item, dict)
                and item.keys() <= {"type", "role", "content"}
                and item.get("type", "message") == "message"
                and item.get("role") in ("system", "developer")
                and isinstance(item.get("content"), str)
            ):
                raise ValueError(
                    "stored_input_filter may only add system or developer text messages"
                )
        if position != len(original):
            raise ValueError("stored_input_filter must preserve the original input")

    def prepare(self, body: dict[str, Any], generation: str | None) -> None:
        # A lost reply may already have appended to a conversation. Never replay it.
        receipt = body["client_metadata"].pop("agents_sdk_completion", None)
        if not generation or generation == self._pending or bool(receipt) != bool(self._pending):
            raise ValueError("Cannot confirm the previous OpenAI response")
        if not all(_supported_tool(tool) for tool in body["tools"]):
            raise ValueError("OpenAI history supports only function tools and Code Mode")
        items = body["input"]
        ids = [item.get("id") for item in items]
        if not all(ids) or ids[: len(self._sent)] != self._sent:
            raise ValueError("Cannot continue a rewritten OpenAI conversation")
        if receipt is not None:
            completed = json.loads(receipt)
            if completed["generation"] != self._pending or not completed["response_id"]:
                raise ValueError("Unmatched OpenAI response")
            expected = {(kind, call_id) for kind, call_id in completed["calls"]}
            # Responses already stored the model output. Only send the matching
            # results, even when Core itself rejected a call before dispatch.
            calls, results = set(), set()
            outputs = []
            for item in items[len(self._sent) :]:
                kind = item["type"]
                if kind in ("function_call", "custom_tool_call"):
                    key = (kind, item["call_id"])
                    if key in calls:
                        raise ValueError("Repeated stored tool call")
                    calls.add(key)
                elif kind in ("function_call_output", "custom_tool_call_output"):
                    results.add((kind.removesuffix("_output"), item["call_id"]))
                    outputs.append(item)
                elif kind != "reasoning" and not (
                    kind == "message" and item.get("role") == "assistant"
                ):
                    raise ValueError("Unexpected stored response item")
            if (
                not expected
                or len(expected) != len(completed["calls"])
                or len(outputs) != len(expected)
                or calls != expected
                or results != expected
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


def _supported_tool(tool: dict[str, Any]) -> bool:
    if tool.get("namespace"):
        return False
    if tool.get("type") == "custom":
        return tool.get("name") == "exec"
    if tool.get("type") == "namespace":
        return tool.get("name") == "direct_tools" and all(
            entry.get("type") == "function" for entry in tool["tools"]
        )
    return tool.get("type") == "function"
