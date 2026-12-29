from __future__ import annotations

import subprocess
import sys

import pytest

pytest.importorskip("litellm")


def test_litellm_logging_patch_env_var_controls_application() -> None:
    """Assert the serializer patch only applies when the env var is enabled."""
    # Reloading LiteLLM in the pytest worker breaks Logging identity checks in the Responses bridge.
    script = """
import importlib
import os

os.environ.pop("OPENAI_AGENTS_ENABLE_LITELLM_SERIALIZER_PATCH", None)
from litellm.litellm_core_utils import litellm_logging
from agents.extensions.models import litellm_model

assert hasattr(
    litellm_logging,
    "_extract_response_obj_and_hidden_params",
), "LiteLLM removed _extract_response_obj_and_hidden_params; revisit warning patch."
assert getattr(litellm_logging, "_openai_agents_patched_serializer_warnings", False) is False

os.environ["OPENAI_AGENTS_ENABLE_LITELLM_SERIALIZER_PATCH"] = "true"
importlib.reload(litellm_model)
assert getattr(litellm_logging, "_openai_agents_patched_serializer_warnings", False) is True
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=60)
