"""Bind opaque engine snapshots to the exact replay prefix owned by the Runner."""

from __future__ import annotations

import base64
import hashlib
import json
import zlib
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


def _digest(value: Any) -> str:
    # Field order can be visible when an SDK tool payload is serialized for the model.
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


class _ThreadState(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    count: int = Field(gt=0)
    sdk_digest: str
    identity: str
    snapshot: str = Field(repr=False)

    def matches(self, items: list[Any]) -> bool:
        return self.count <= len(items) and _digest(items[: self.count]) == self.sdk_digest

    @classmethod
    def for_history(cls, items: list[Any], identity: str, snapshot: str) -> _ThreadState:
        return cls(
            count=len(items), sdk_digest=_digest(items), identity=identity, snapshot=snapshot
        )

    @classmethod
    def unpack(cls, revision: str) -> tuple[str, _ThreadState | None]:
        nonce, _, suffix = revision.partition(":")
        kind, separator, payload = suffix.partition(":")
        if not separator or len(nonce) != 32 or not all(c in "0123456789abcdef" for c in nonce):
            return revision, None
        if kind == "codex":
            return nonce, cls.model_validate_json(payload)
        if kind != "codex-z1":
            return revision, None

        compressed = base64.b64decode(payload, validate=True)
        if base64.b64encode(compressed).decode("ascii") != payload:
            raise ValueError("Invalid checkpoint encoding.")
        stream = zlib.decompressobj()
        raw = bytearray()
        # Bound each inflate allocation while allowing large trusted session records.
        for offset in range(0, len(compressed), 4096):
            raw.extend(stream.decompress(compressed[offset : offset + 4096]))
            if stream.unused_data:
                raise ValueError("Trailing checkpoint data.")
        if not stream.eof:
            raise ValueError("Incomplete checkpoint data.")
        return nonce, cls.model_validate_json(raw)

    def pack(self, revision: str) -> str:
        # Older readers treat this distinct marker as opaque and replay the SDK history.
        compressed = zlib.compress(self.model_dump_json().encode("utf-8"))
        return revision + ":codex-z1:" + base64.b64encode(compressed).decode("ascii")
