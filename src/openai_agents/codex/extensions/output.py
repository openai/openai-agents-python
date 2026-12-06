"""Application acceptance of settled text, without forwarding provisional output."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from openai_agents.codex.items import MessageItem
from openai_agents.codex.result import RunResult
from openai_agents.codex.stream import TurnStream


@dataclass(frozen=True, kw_only=True)
class AcceptedOutput:
    """One acceptance notification containing the complete settled text."""

    text: str
    turn_id: str
    type: Literal["accepted_output"] = field(default="accepted_output", init=False)


class OutputRejected(Exception):
    """No final text, or rejection by the application check."""


async def accept_output(
    source: TurnStream | Awaitable[RunResult],
    *,
    check: Callable[[str], Awaitable[bool]],
    on_progress: Callable[[], Awaitable[None]] | None = None,
) -> AcceptedOutput:
    """Consume one turn exclusively and return its text only after application acceptance.

    Pass a stream or a run awaitable from an Agent or Session.

    Each non-result stream event triggers on_progress without exposing event payloads.

    Progress conveys activity only, never accepted text or completion.

    Stream exhaustion, successful get_final_result(), and closure precede the check.

    Native run APIs await configured storage before delivering the result.

    Exceptions and cancellation propagate. OutputRejected messages omit the candidate.

    Call once per source, with no other consumer. Publish the returned notification once.

    No retries, external publication, delivery deduplication, or incremental acceptance occur here.

    To keep rejected answers out of saved history, pass `output_guardrail` to the
    agent instead. This display check runs after saving and cannot undo tool effects.

    The check receives candidate text and must keep it private until acceptance.

    Raw source events, results, and exceptions remain trusted application data, without redaction.
    """
    if isinstance(source, TurnStream):
        async with source:
            async for event in source:
                if not isinstance(event, RunResult) and on_progress is not None:
                    await on_progress()
            result = await source.get_final_result()
    else:
        result = await source

    text = result.final_output
    if text is None:
        raise OutputRejected("Turn completed without final text")
    for item in reversed(result.new_items):
        if isinstance(item, MessageItem) and item.role == "assistant":
            if item.phase == "commentary":
                raise OutputRejected("Turn ended with commentary")
            break
    if await check(text) is not True:
        raise OutputRejected("Output rejected by the application check")
    return AcceptedOutput(text=text, turn_id=result.turn_id)
