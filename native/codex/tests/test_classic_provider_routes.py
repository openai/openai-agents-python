"""Check routing metadata without sending a provider request."""

import pytest

from openai_agents.classic.testing import ScriptedModel


def test_custom_models_do_not_opt_into_a_provider_api() -> None:
    assert ScriptedModel([])._provider_adapter() is None


@pytest.mark.parametrize("api", ["chat_completions", "responses"])
def test_any_llm_preserves_the_api_and_qualified_name(api) -> None:
    pytest.importorskip("any_llm")
    from openai_agents.classic.extensions.models.any_llm_model import AnyLLMModel

    model = AnyLLMModel(model="openai/fixture", api=api, api_key="synthetic")
    assert model._provider_adapter() == (api, "openai/fixture")


def test_litellm_preserves_the_qualified_name(monkeypatch) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    monkeypatch.setenv("LITELLM_TELEMETRY", "False")
    pytest.importorskip("litellm")
    from openai_agents.classic.extensions.models.litellm_model import LitellmModel

    model = LitellmModel(model="openrouter/openai/fixture")
    assert model._provider_adapter() == ("chat_completions", "openrouter/openai/fixture")
