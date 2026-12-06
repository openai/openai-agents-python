from dataclasses import dataclass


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
    """Actor/child response receipts in arrival order; excludes private Guardian reviews."""

    thread: TokenUsage | None = None
    """All reported tokens in the conversation through the completed turn."""

    model_context_window: int | None = None

    steps: int | None = None
    """Admitted actor/child decision and compaction requests, or None when uncapped.

    A child reports the cumulative count for the shared run. Its response
    receipts cover only its own requests. A failed or cancelled request
    can consume a step without producing a response receipt.

    Private Guardian review requests are excluded.
    """

    @property
    def turn(self) -> TokenUsage | None:
        """Exact total for these responses, when all supplied usage."""
        counts = [response.tokens for response in self.responses if response.tokens is not None]
        if not counts or len(counts) != len(self.responses):
            return None
        return TokenUsage(
            input_tokens=sum(c.input_tokens for c in counts),
            cached_input_tokens=sum(c.cached_input_tokens for c in counts),
            cache_write_input_tokens=sum(c.cache_write_input_tokens for c in counts),
            output_tokens=sum(c.output_tokens for c in counts),
            reasoning_output_tokens=sum(c.reasoning_output_tokens for c in counts),
            total_tokens=sum(c.total_tokens for c in counts),
        )
