"""Correlate successful skill reads with the inputs dispatched by one Runner invocation."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING

from ...tracing import TurnSpanData, get_current_span

if TYPE_CHECKING:
    from ...run_config import ModelInputData


@dataclass(repr=False)
class _Deliveries:
    # Retain fingerprints instead of keeping a copy of each tool result.
    reads: dict[str, tuple[str, bytes]] = field(default_factory=dict)
    selected: dict[str, str] = field(default_factory=dict)


_current: ContextVar[_Deliveries | None] = ContextVar("skill_deliveries", default=None)


@contextmanager
def track_skill_deliveries(*, disabled: bool) -> Iterator[None]:
    """Isolate nested runs even when they share a trace or call IDs."""
    state = None if disabled else _Deliveries()
    token = _current.set(state)
    try:
        yield
    finally:
        _current.reset(token)
        if state:
            state.reads.clear()
            state.selected.clear()


def _fingerprint(text: str) -> bytes:
    return sha256(text.encode("utf-8", "surrogatepass")).digest()


def _matches_document(output: object, digest: bytes) -> bool:
    if isinstance(output, str):
        return _fingerprint(output) == digest
    # An input filter can preserve the document in a structured tool result.
    if isinstance(output, list):
        for part in output:
            if isinstance(part, dict) and part.get("type") == "input_text":
                text = part.get("text")
                if isinstance(text, str) and _fingerprint(text) == digest:
                    return True
    return False


def record_read(call_id: str, name: str, document: str) -> None:
    # A run can stop at the tool result, or a filter can replace it. Count delivery
    # only when a later model input contains the same call ID and document.
    if state := _current.get():
        state.reads[call_id] = (name, _fingerprint(document))


def record_selection(name: str, section: str) -> None:
    if state := _current.get():
        state.selected[name] = section


def trace_skill_delivery(request: ModelInputData, *, include_sensitive_data: bool) -> None:
    """Report the first matching dispatch for each read, after input filters and guardrails."""
    state = _current.get()
    if not state or not (state.reads or state.selected):
        return

    span = get_current_span()
    if span is None or not isinstance(span.span_data, TurnSpanData):
        state.selected.clear()
        return
    turn = span.span_data

    def add(name: str, via: str) -> None:
        if turn.skills is None:
            turn.skills = {}
        turn.skills.setdefault(via, []).append(name if include_sensitive_data else None)

    for name, section in state.selected.items():
        if section in (request.instructions or ""):
            add(name, "instructions")
    state.selected.clear()

    if state.reads:
        for item in request.input:
            if not isinstance(item, dict) or item.get("type") != "function_call_output":
                continue
            call_id = item.get("call_id")
            if not isinstance(call_id, str):
                continue
            read = state.reads.get(call_id)
            if read and _matches_document(item.get("output"), read[1]):
                add(read[0], "read_skill")
                del state.reads[call_id]
