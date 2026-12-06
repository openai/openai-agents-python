"""Explicit controls for native core context compaction."""

from dataclasses import dataclass


@dataclass(frozen=True, kw_only=True)
class RunLimits:
    """Configure core compaction without changing the bound model or history owner.

    On new sessions, omitted Agent.limits and RunLimits() disable automatic compaction.
    On resume, omission retains saved controls; explicit RunLimits replaces them.
    RunLimits() turns automatic compaction off, including post-turn compaction.
    Manual Session.compact() remains available. With auto_compact=True, an omitted
    token limit uses the catalog threshold. Core owns counting and can clamp a
    fixed threshold to the model's effective context window.

    context_window overrides core's model context window before catalog headroom
    is reserved. Usage.model_context_window reports the effective usable window,
    which can be smaller than this override. It is not a hard request-token cap.
    context_reminder_tokens enables core's token-budget reminder
    path, which may also change how core compacts. post_turn_compact_threshold_percent
    selects core's supported post-turn policy; zero disables that trigger alone.
    compact_prompt is a session-wide override for the local compaction prompt.
    Remote compaction may use its provider-defined prompt instead.

    These are core controls, not Responses context_management or a tokenizer API.
    Python thresholds and counters during an active native turn are unsupported.
    With automatic compaction off, a full reported context pauses the next
    generation with RunError(code="context_window_exceeded"). This check uses
    core's latest context count. It cannot predict the size of new input or
    tool output or enforce a hard cap when counts or the window are unknown.
    """

    auto_compact: bool = False
    auto_compact_token_limit: int | None = None
    context_reminder_tokens: int | None = None
    context_window: int | None = None
    compact_prompt: str | None = None
    post_turn_compact_threshold_percent: int | None = None

    def __post_init__(self) -> None:
        if type(self.auto_compact) is not bool:
            raise TypeError("auto_compact must be a boolean")
        for value in (self.auto_compact_token_limit, self.context_reminder_tokens):
            if value is not None and (
                not self.auto_compact or type(value) is not int or not 0 < value < 2**63
            ):
                raise ValueError("Compaction thresholds require auto_compact and positive tokens")
        if self.context_window is not None and (
            type(self.context_window) is not int or not 0 < self.context_window < 2**31
        ):
            raise ValueError("context_window must be a positive 32-bit integer")
        if self.compact_prompt is not None and (
            not isinstance(self.compact_prompt, str) or not self.compact_prompt.strip()
        ):
            raise ValueError("compact_prompt must be a nonempty string")
        percent = self.post_turn_compact_threshold_percent
        if percent is not None and (
            type(percent) is not int
            or not 0 <= percent <= 100
            or (not self.auto_compact and percent != 0)
        ):
            raise ValueError(
                "Post-turn compaction requires auto_compact and a percent from 0 to 100"
            )
