from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, fields as fields
from typing import Any

from openai_agents.classic.exceptions import UserError as UserError

from .payloads import _coerce_options

AbortSignal = asyncio.Event


@dataclass(frozen=True)
class TurnOptions:
    # JSON schema used by Codex for structured output.
    output_schema: dict[str, Any] | None = None
    # Cancellation signal for the Codex CLI subprocess.
    signal: AbortSignal | None = None
    # Abort the Codex CLI if no events arrive within this many seconds.
    idle_timeout_seconds: float | None = None


def coerce_turn_options(
    options: TurnOptions | Mapping[str, Any] | None,
) -> TurnOptions | None:
    return _coerce_options(options, TurnOptions)
