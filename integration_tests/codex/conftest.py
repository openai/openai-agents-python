from collections.abc import Iterator
from importlib.util import find_spec
from pathlib import Path

import pytest

from .mock_responses import MockModel, mock_responses

# The standard SDK integration profiles only install the Python wheel.
if find_spec("_openai_agents_codex") is None:
    collect_ignore_glob = ["test_*.py"]


@pytest.fixture
def mock_model(tmp_path: Path) -> Iterator[MockModel]:
    """Script model requests made by Agent.run or Engine in this test."""
    with mock_responses(tmp_path) as model:
        yield model


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """An empty working directory for sandboxed commands."""
    path = tmp_path / "workspace"
    path.mkdir()
    return path
