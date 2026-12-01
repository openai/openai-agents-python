"""Pair a completed native thread with the SDK history that owns it."""

import hashlib
import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


def history_digest(items: Any) -> str:
    # Replaying SDK tool calls and outputs can turn field order into model-visible text.
    data = json.dumps(items, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


class CodexThreadState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    count: int = Field(gt=0)
    sdk_digest: str
    identity: str
    snapshot: str = Field(repr=False)

    def matches_sdk(self, items: list[Any]) -> bool:
        # Check the actual saved prefix after hooks, guards and any rewind.
        return len(items) >= self.count and self.sdk_digest == history_digest(items[: self.count])
