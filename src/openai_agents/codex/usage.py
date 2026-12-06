from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import chain


@dataclass(frozen=True, kw_only=True)
class TokenUsage:
    """Provider counts. Cached and reasoning tokens are subsets of input and output."""

    input_tokens: int
    cached_input_tokens: int
    cache_write_input_tokens: int
    output_tokens: int
    reasoning_output_tokens: int
    total_tokens: int


@dataclass(frozen=True, kw_only=True)
class ResponseUsage:
    response_id: str
    tokens: TokenUsage | None


@dataclass(frozen=True, kw_only=True)
class Usage:
    responses: list[ResponseUsage]
    """Completed responses from the parent thread in this turn, in arrival order."""

    thread: TokenUsage | None = None
    """All reported tokens in the parent thread through the completed turn."""

    model_context_window: int | None = None
    _subagent_tokens: list[TokenUsage | None] = field(default_factory=list, repr=False)

    @property
    def turn(self) -> TokenUsage | None:
        """Tokens for the parent's completed responses in this turn, when known."""
        return self._total(())

    @property
    def turn_with_subagents(self) -> TokenUsage | None:
        """Tokens for responses completed by the parent and its native subagents this turn.

        Earlier turns, private Guardian reviews and agents called as tools are excluded.
        On a RunError, only responses observed before the failure count.
        Returns None if no response completed or any response omitted usage.
        """
        return self._total(self._subagent_tokens)

    def _total(self, subagents: Iterable[TokenUsage | None]) -> TokenUsage | None:
        counts = []
        for tokens in chain((response.tokens for response in self.responses), subagents):
            if tokens is None:
                return None
            counts.append(tokens)
        if not counts:
            return None
        return TokenUsage(
            input_tokens=sum(c.input_tokens for c in counts),
            cached_input_tokens=sum(c.cached_input_tokens for c in counts),
            cache_write_input_tokens=sum(c.cache_write_input_tokens for c in counts),
            output_tokens=sum(c.output_tokens for c in counts),
            reasoning_output_tokens=sum(c.reasoning_output_tokens for c in counts),
            total_tokens=sum(c.total_tokens for c in counts),
        )
