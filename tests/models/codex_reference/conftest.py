from collections.abc import Iterator
from importlib.util import find_spec
from pathlib import Path

import pytest

from agents.models._codex_session.testing import MockModel, mock_responses
from tests.models.test_codex_sandbox import cli as cli


@pytest.fixture
def native_runtime() -> None:
    if find_spec("agents.models._codex_native") is None:
        pytest.skip("Install the SDK's embedded Codex extension to exercise this path.")


@pytest.fixture
def mock_model(tmp_path: Path, native_runtime: None) -> Iterator[MockModel]:
    """Script model requests made by Agent.run or Engine in this test."""
    with mock_responses(tmp_path) as model:
        yield model


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """An empty working directory for sandboxed commands."""
    path = tmp_path / "workspace"
    path.mkdir()
    return path
