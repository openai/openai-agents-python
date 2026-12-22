"""Run the component examples with a live GPT model and synthetic business data."""

import os

MODEL = "gpt-6.3-astra"


def live_model() -> str:
    """Require a service account before running these paid demonstrations."""
    if (
        os.environ.get("OPENAI_API_KEY_SOURCE") != "service-account"
        or "OPENAI_API_KEY" not in os.environ
    ):
        raise SystemExit("Load service-account credentials before running a component example.")
    return MODEL
