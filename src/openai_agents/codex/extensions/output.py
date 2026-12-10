"""Application acceptance and replaceable display text."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from openai_agents.codex.events import ItemCompleted, ItemStarted, RunEvent, RunRetrying, TextDelta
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

    text = result.output_text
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


@dataclass
class _DisplayMessage:
    item_id: str | None
    text: str
    completed: bool = False


class StreamText:
    """Build replaceable display text from one turn's provisional events.

    Pass every event to ``update`` and replace the displayed text with each returned snapshot.
    Do not append snapshots.

    Deltas appear immediately. A retry or the end of the turn clears unfinished text.
    A new assistant message also clears it because Codex can retry without a notice.
    Completed messages remain, separated by a blank line.

    This display helper leaves source events unchanged and does not validate or accept text.
    Use ``accept_output`` when text needs application approval. Create a new instance for each turn.
    """

    def __init__(self) -> None:
        self._messages: list[_DisplayMessage] = []

    @property
    def text(self) -> str:
        return "\n\n".join(message.text for message in self._messages)

    def update(self, event: RunEvent) -> str | None:
        """Return a replacement snapshot when text changes, otherwise None."""
        before = self.text
        if isinstance(event, TextDelta):
            self._message(event.item_id).text += event.delta
        elif isinstance(event, ItemStarted) and isinstance(event.item, MessageItem):
            if event.item.role == "assistant":
                self._drop_drafts()
        elif isinstance(event, ItemCompleted) and isinstance(event.item, MessageItem):
            if event.item.role != "assistant":
                return None
            message = self._message(event.item.id)
            message.text = event.item.text
            message.completed = True
        elif isinstance(event, (RunRetrying, RunResult)):
            self._drop_drafts()
        after = self.text
        return after if after != before else None

    def _message(self, item_id: str | None) -> _DisplayMessage:
        for message in self._messages:
            if item_id is not None and message.item_id == item_id:
                return message
        self._drop_drafts()
        message = _DisplayMessage(item_id=item_id, text="")
        self._messages.append(message)
        return message

    def _drop_drafts(self) -> None:
        self._messages = [message for message in self._messages if message.completed]
