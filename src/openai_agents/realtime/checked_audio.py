"""Opt-in acceptance of a complete WebSocket audio response before playback."""

from __future__ import annotations

import base64
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any


class CheckedAudioRejected(RuntimeError):
    """Checked audio was rejected or its configuration is unsupported."""


@dataclass(frozen=True, kw_only=True)
class CheckedAudioPolicy:
    """Approve actual audio bytes and its final transcript before any output delivery.

    The async check must return True. max_buffer_bytes bounds retained response
    payloads, including encoded audio and transcript events.
    The check receives untrusted model output and must cooperate with cancellation.
    Regenerate TTS from accepted text when redaction changes speech.

    This mode supports one PCM16, 24 kHz audio item per manually requested response,
    with VAD, tools, SIP, custom URLs, and server tracing disabled. Put required
    output checks in the policy. Session and agent output guardrails run too late
    for checked playback, so the session rejects them. Raw server events and partial
    transcripts are omitted. Responses run outside provider conversation history.
    Report fully played audio to RealtimePlaybackTracker before the next user item
    or manual response. Only then does the model add the approved transcript to
    provider context. Unreported or partially played speech stays out of later
    requests. Interrupting a partial clip removes its local transcript because
    the transport cannot align spoken words to a partial clip. Rejecting a response
    closes the connection. Input checks and playback remain application-owned.
    """

    check: Callable[[bytes, str], Awaitable[bool]]
    max_buffer_bytes: int

    def __post_init__(self) -> None:
        if not callable(self.check):
            raise TypeError("check must be callable")
        if type(self.max_buffer_bytes) is not int or self.max_buffer_bytes <= 0:
            raise ValueError("max_buffer_bytes must be a positive integer")


@dataclass
class _AudioResponse:
    response_id: str
    created: dict[str, Any]
    size: int = 0
    item_id: str | None = None
    audio: list[dict[str, Any]] = field(default_factory=list)
    data: bytearray = field(default_factory=bytearray)
    audio_done: bool = False
    transcript_done: str | None = None
    checking: bool = False
    releasing: bool = False
    interrupted: bool = False

    def collect(self, event: dict[str, Any], limit: int) -> None:
        self.size += len(json.dumps(event).encode())
        if self.size > limit or self.checking or self.releasing:
            raise CheckedAudioRejected("Checked audio response exceeded its boundary")
        if event.get("response_id", self.response_id) != self.response_id:
            raise CheckedAudioRejected("Checked audio response identity changed")
        kind = event["type"]
        if kind in {"response.output_item.added", "response.output_item.done"}:
            item = event["item"]
            if item.get("type") != "message" or item.get("role") != "assistant":
                raise CheckedAudioRejected("Checked audio does not support mixed output")
            if not item.get("id") or self.item_id not in (None, item["id"]):
                raise CheckedAudioRejected("Checked audio requires one audio item")
            self.item_id = item["id"]
            for part in item.get("content") or []:
                if part.get("type") != "output_audio" or part.get("audio") or part.get("text"):
                    raise CheckedAudioRejected("Checked audio does not support mixed output")
        if kind in {"response.content_part.added", "response.content_part.done"}:
            part = event["part"]
            if (
                part.get("type") not in {"audio", "output_audio"}
                or part.get("audio")
                or part.get("text")
            ):
                raise CheckedAudioRejected("Checked audio does not support mixed output")
        if kind in {
            "response.content_part.added",
            "response.content_part.done",
            "response.output_audio.delta",
            "response.output_audio.done",
            "response.output_audio_transcript.done",
            "response.output_audio_transcript.delta",
        }:
            item_id = event.get("item_id")
            if not item_id or event.get("content_index") != 0 or event.get("output_index") != 0:
                raise CheckedAudioRejected("Checked audio requires one audio item")
            if self.item_id is not None and self.item_id != item_id:
                raise CheckedAudioRejected("Checked audio requires one audio item")
            self.item_id = item_id
        if kind == "response.output_audio.delta":
            if self.audio_done:
                raise CheckedAudioRejected("Checked audio arrived after audio completion")
            data = base64.b64decode(event["delta"], validate=True)
            self.data.extend(data)
            self.audio.append(event)
        elif kind == "response.output_audio.done":
            self.audio_done = True
        elif kind == "response.output_audio_transcript.done":
            if self.transcript_done is not None:
                raise CheckedAudioRejected("Checked audio transcript completed twice")
            self.transcript_done = event["transcript"]
        elif kind not in {
            "response.output_audio_transcript.delta",
            "response.output_item.added",
            "response.output_item.done",
            "response.content_part.added",
            "response.content_part.done",
            "response.done",
        }:
            raise CheckedAudioRejected("Unsupported checked audio response")

    def complete(self, response: Any) -> tuple[Any, str]:
        output = response.output or []
        if (
            response.id != self.response_id
            or response.conversation_id is not None
            or response.status != "completed"
            or len(output) != 1
        ):
            raise CheckedAudioRejected("Checked audio did not complete successfully")
        item = output[0]
        content = getattr(item, "content", None) or []
        if (
            item.type != "message"
            or getattr(item, "role", None) != "assistant"
            or item.id != self.item_id
            or getattr(item, "status", None) != "completed"
            or len(content) != 1
            or content[0].type != "output_audio"
            or content[0].audio is not None
            or content[0].text is not None
            or not self.data
            or len(self.data) % 2 != 0
            or not self.audio_done
            or not self.transcript_done
            or content[0].transcript != self.transcript_done
        ):
            raise CheckedAudioRejected("Checked audio requires one completed audio transcript")
        self.checking = True
        return item, self.transcript_done
