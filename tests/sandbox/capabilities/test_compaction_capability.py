from __future__ import annotations

from typing import cast

import pytest

from agents.items import TResponseInputItem
from agents.sandbox.capabilities import (
    Compaction,
    CompactionModelInfo,
    DynamicCompactionPolicy,
    StaticCompactionPolicy,
)


class TestCompactionCapability:
    @pytest.mark.parametrize("params", [{}, {"model": "gpt-6.2-sol"}])
    def test_sampling_params_uses_static_threshold(self, params: dict[str, str]) -> None:
        """Tests compaction emits Responses API context management settings."""

        capability = Compaction(policy=StaticCompactionPolicy(threshold=123))

        sampling_params = capability.sampling_params(params)

        assert sampling_params == {
            "context_management": [
                {
                    "type": "compaction",
                    "compact_threshold": 123,
                }
            ]
        }
        assert isinstance(capability.policy, StaticCompactionPolicy)

    def test_sampling_params_uses_explicit_dynamic_policy(self) -> None:
        policy = DynamicCompactionPolicy(
            model_info=CompactionModelInfo(context_window=400_000), threshold=0.5
        )
        sampling_params = Compaction(policy=policy).sampling_params({"model": "gpt-6.2-sol"})

        assert sampling_params["context_management"][0]["compact_threshold"] == 200_000

    def test_sampling_params_infers_hyphenated_model_threshold(self) -> None:
        capability = Compaction()

        sampling_params = capability.sampling_params({"model": "gpt-5-2"})

        assert sampling_params == {
            "context_management": [
                {
                    "type": "compaction",
                    "compact_threshold": 360_000,
                }
            ]
        }

    @pytest.mark.parametrize(
        ("model", "expected_threshold"),
        [("gpt-5.6-sol", 942_818), ("openai/gpt-6.2-sol", 945_000)],
    )
    def test_sampling_params_infers_dynamic_threshold(
        self, model: str, expected_threshold: int
    ) -> None:
        capability = Compaction()

        sampling_params = capability.sampling_params({"model": model})

        assert sampling_params == {
            "context_management": [
                {
                    "type": "compaction",
                    "compact_threshold": expected_threshold,
                }
            ]
        }

    @pytest.mark.parametrize("model", ["azure-prod-deployment", "gpt-6.2-unknown"])
    def test_sampling_params_falls_back_for_unknown_model(self, model: str) -> None:
        capability = Compaction()

        sampling_params = capability.sampling_params({"model": model})

        assert sampling_params == {
            "context_management": [
                {
                    "type": "compaction",
                    "compact_threshold": 240_000,
                }
            ]
        }

    def test_process_context_keeps_items_from_last_compaction(self) -> None:
        """Tests compaction truncates history to the last compaction item, inclusive."""

        capability = Compaction()
        context: list[TResponseInputItem] = [
            {"type": "message", "role": "user", "content": "old-1"},
            cast(TResponseInputItem, {"type": "compaction", "summary": "first"}),
            {"type": "message", "role": "assistant", "content": "between"},
            cast(TResponseInputItem, {"type": "compaction", "summary": "second"}),
            {"type": "message", "role": "assistant", "content": "latest"},
        ]

        processed = capability.process_context(context)

        assert processed == context[3:]

    def test_process_context_returns_original_when_no_compaction(self) -> None:
        """Tests compaction leaves context unchanged when no compaction item exists."""

        capability = Compaction()
        context: list[TResponseInputItem] = [
            {"type": "message", "role": "user", "content": "hello"},
            {"type": "message", "role": "assistant", "content": "world"},
        ]

        processed = capability.process_context(context)

        assert processed == context

    def test_rejects_unsupported_policy_type(self) -> None:
        with pytest.raises(ValueError, match="Unsupported compaction policy type: 'unknown'"):
            Compaction.model_validate({"policy": {"type": "unknown"}})
