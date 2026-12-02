from collections.abc import Iterator
from pathlib import Path

import pytest

from openai_agents.codex.testing import MockModel, mock_responses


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
