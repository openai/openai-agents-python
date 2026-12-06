"""Validate the text replay subset used by the Python model transport."""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel

from openai_agents.codex.errors import RunError


def _reject_constant(_text: str) -> Any:
    raise ValueError("Non-standard JSON constant")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, child in pairs:
        if key in value:
            raise ValueError("Duplicate JSON member")
        value[key] = child
    return value


def _instance_size(value: Any, depth: int = 0) -> int:
    if depth > 32:
        raise ValueError("JSON exceeds the depth limit")
    if isinstance(value, dict):
        return 1 + len(value) + sum(_instance_size(child, depth + 1) for child in value.values())
    if isinstance(value, list):
        return 1 + sum(_instance_size(child, depth + 1) for child in value)
    return 1


def _content(parts: Any) -> None:
    if not isinstance(parts, list) or not parts:
        raise _invalid()
    for part in parts:
        _fields(part, "type", "text")
        if part.get("type") != "input_text" or not isinstance(part.get("text"), str):
            raise _invalid()


def _invalid() -> RunError:
    return RunError("Invalid or ungranted model response", code="invalid_response")


def _json_payload(value: Any) -> str:
    try:
        return json.dumps(value, allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError):
        pass
    # Serialization errors can include private provider values; keep them out of the reader.
    raise _invalid()


def _fields(item: object, *fields: str) -> None:
    if not isinstance(item, dict) or item.keys() - set(fields):
        raise _invalid()


def _id(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 1024
        or not value.isprintable()
        or not value.strip()
    ):
        raise _invalid()
    return value


def _name(value: Any) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value):
        raise _invalid()


def _arguments(text: Any) -> dict[str, Any]:
    if not isinstance(text, str) or len(text) > 1_048_576:
        raise _invalid()
    try:
        args = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        if isinstance(args, dict) and _instance_size(args) <= 65_536:
            # Catch exponent overflow and escaped lone surrogates before dispatch.
            json.dumps(args, allow_nan=False, ensure_ascii=False).encode()
            return args
    except (ValueError, RecursionError, OverflowError):
        pass
    raise _invalid()


def _model_item(raw: object) -> dict[str, Any]:
    # Pydantic's default warnings include invalid values. Validate the supported
    # input shape below without writing private provider data to stderr.
    if isinstance(raw, BaseModel):
        raw = raw.model_dump(exclude_unset=True, by_alias=True, warnings=False)
    if not isinstance(raw, dict):
        raise _invalid()
    return {k: v for k, v in raw.items() if v is not None and k != "created_by"}


def _check_model_item(item: dict[str, Any]) -> dict[str, Any] | None:
    """Check role and completion before a call, or before replaying assistant data."""
    _json_payload(item)
    if item.get("status") not in (None, "completed"):
        raise _invalid()
    if "id" in item:
        _id(item["id"])
    common = ("type", "id", "status", "provider_data")
    data = item.get("provider_data", {})
    _fields(
        data,
        "model",
        "response_id",
        "_chat_completions_reasoning_field",
        "thought_signature",
        "thinking_blocks",
    )
    if any(not isinstance(v, str) for k, v in data.items() if k != "thinking_blocks"):
        raise _invalid()
    if "thinking_blocks" in data:
        if not isinstance(data["thinking_blocks"], list):
            raise _invalid()
        for block in data["thinking_blocks"]:
            _fields(block, "type", "thinking", "signature", "data")
            if block.get("type") not in ("thinking", "redacted_thinking") or any(
                not isinstance(value, str) for value in block.values()
            ):
                raise _invalid()
    kind = item.get("type")
    if kind == "function_call":
        _fields(
            item, *common, "name", "namespace", "call_id", "arguments", "caller", "async", "async_"
        )
        if (
            _id(item.get("call_id")).startswith("sdk_external_")
            or item.get("caller") not in (None, {"type": "direct"})
            or item.get("async", False) is not False
            or item.get("async_", False) is not False
        ):
            raise _invalid()
        _name(item.get("name"))
        if "namespace" in item:
            _name(item["namespace"])
        return _arguments(item.get("arguments"))
    if kind == "reasoning":
        _fields(item, *common, "content", "summary", "encrypted_content")
        if item.get("encrypted_content") is not None and not isinstance(
            item["encrypted_content"], str
        ):
            raise _invalid()
        for key, part_type in (("content", "reasoning_text"), ("summary", "summary_text")):
            parts = item.get(key, [])
            if not isinstance(parts, list):
                raise _invalid()
            for part in parts:
                _fields(part, "type", "text")
                if part.get("type") != part_type or not isinstance(part.get("text"), str):
                    raise _invalid()
        return None
    if kind != "message" or item.get("role") != "assistant":
        raise _invalid()
    _fields(item, *common, "role", "content", "phase")
    if item.get("phase") not in (None, "commentary", "final_answer"):
        raise _invalid()
    if not isinstance(item.get("content"), list):
        raise _invalid()
    for part in item["content"]:
        if isinstance(part, dict) and part.get("type") == "refusal":
            raise RunError("Model refused", code="model_refused")
        _fields(part, "type", "text", "annotations", "logprobs")
        if part.get("type") != "output_text" or not isinstance(part.get("text"), str):
            raise _invalid()
    return None


def _check_history(
    history: list[dict[str, Any]],
) -> set[str]:
    """Accept only completed pairs and user, assistant or standalone tool data."""
    seen: set[str] = set()
    pending: set[str] = set()
    for item in history:
        kind = item.get("type")
        if kind == "function_call_output":
            _fields(item, "type", "call_id", "output")
            if item.get("call_id") not in pending or not isinstance(item.get("output"), str):
                raise _invalid()
            pending.remove(item["call_id"])
        elif item.get("role") == "user":
            _fields(item, "role", "content")
            if pending:
                raise _invalid()
            _content(item["content"])
        else:
            _check_model_item(item)
            if kind == "function_call":
                key = item["call_id"]
                if key in seen:
                    raise _invalid()
                seen.add(key)
                pending.add(key)
    if pending:
        raise _invalid()
    return seen
