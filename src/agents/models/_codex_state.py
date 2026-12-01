"""Bind opaque engine snapshots to the exact replay prefix owned by the Runner."""

from __future__ import annotations

import hashlib
import json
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
        # The revision is opaque to v1/v2 readers. They compare the full record and replay history.
        nonce, marker, payload = revision.partition(":codex:")
        if marker and len(nonce) == 32 and all(c in "0123456789abcdef" for c in nonce):
            return nonce, cls.model_validate_json(payload)
        return revision, None

    def pack(self, revision: str) -> str:
        return revision + ":codex:" + self.model_dump_json()
