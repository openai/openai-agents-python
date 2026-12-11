"""Check MongoDB fixture diagnostics in isolated interpreters without a database."""

from pathlib import Path

import pytest

pytest_plugins = ("pytester",)


def prepare_fixture(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    # Neither optional driver imports nor SDK imports may alter the parent suite.
    source = Path(__file__).resolve().parents[3] / "integration_tests/containers/test_mongodb.py"
    pytester.makepyfile(mongodb_fixture=source.read_text())
    pytester.makeini(
        """
[pytest]
asyncio_mode = auto
asyncio_default_fixture_loop_scope = session
markers =
    containers: container integration tests
    timeout: integration test timeout
"""
    )
    monkeypatch.delenv("PYTHONPATH", raising=False)


def test_construction_failure_diagnostics(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepare_fixture(pytester, monkeypatch)
    pytester.makeconftest(
        """
import pytest
import mongodb_fixture as mongodb

db = mongodb.db

@pytest.fixture
def server():
    return mongodb.MongoServer('INERT_OPTIONAL_CONFIGURATION_SENTINEL')

@pytest.fixture
def commands():
    return object()

@pytest.fixture(autouse=True)
def reject_client(monkeypatch):
    def reject(value, **kwargs):
        try:
            raise RuntimeError(value)
        except RuntimeError as cause:
            raise ValueError(value) from cause
    monkeypatch.setattr(mongodb, 'AsyncMongoClient', reject)
"""
    )
    pytester.makepyfile(
        """
import pytest

@pytest.mark.asyncio
async def test_database(db):
    pass
"""
    )
    result = pytester.runpytest_subprocess(
        "-q", "--tb=long", "--showlocals", "--junitxml=report.xml", "--asyncio-mode=auto"
    )
    result.assert_outcomes(errors=1)
    output = result.stdout.str() + result.stderr.str() + (pytester.path / "report.xml").read_text()
    assert "MongoDB integration client construction failed" in output
    assert "INERT_OPTIONAL_CONFIGURATION_SENTINEL" not in output


def test_fixture_behavior_is_preserved(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepare_fixture(pytester, monkeypatch)
    pytester.makepyfile(
        test_behavior="""
from typing import Any
from unittest.mock import AsyncMock, MagicMock
import pytest
import mongodb_fixture as mongodb

async def test_database_handling_is_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    database = object()
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.__getitem__.return_value = database
    client.drop_database = AsyncMock()
    factory = MagicMock(return_value=client)
    monkeypatch.setattr(mongodb, "AsyncMongoClient", factory)
    commands = mongodb.Commands()
    fixture = mongodb.db.__wrapped__(mongodb.MongoServer("INERT_ACCEPTED_CONFIGURATION"), commands)

    assert await anext(fixture) is database
    factory.assert_called_once_with("INERT_ACCEPTED_CONFIGURATION", event_listeners=[commands])
    assert client.__getitem__.call_args.args[0].startswith("agents_it_")
    await fixture.aclose()
    client.drop_database.assert_awaited_once_with(database)
    client.__aexit__.assert_awaited_once()


async def test_construction_failure_does_not_retain_driver_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reject(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("INERT_REJECTED_CONFIGURATION")

    monkeypatch.setattr(mongodb, "AsyncMongoClient", reject)
    fixture = mongodb.db.__wrapped__(
        mongodb.MongoServer("INERT_REJECTED_CONFIGURATION"), mongodb.Commands()
    )
    with pytest.raises(pytest.fail.Exception) as caught:
        await anext(fixture)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None


def test_optional_configuration_and_skip_are_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_AGENTS_INTEGRATION_MONGODB_URI", "INERT_ACCEPTED_CONFIGURATION")
    fixture = mongodb.server.__wrapped__()
    assert next(fixture).uri == "INERT_ACCEPTED_CONFIGURATION"
    with pytest.raises(StopIteration):
        next(fixture)

    monkeypatch.delenv("OPENAI_AGENTS_INTEGRATION_MONGODB_URI")

    def unavailable(name: str) -> Any:
        pytest.skip("Optional container dependency unavailable")

    monkeypatch.setattr(mongodb.pytest, "importorskip", unavailable)
    with pytest.raises(pytest.skip.Exception, match="Optional container dependency unavailable"):
        next(mongodb.server.__wrapped__())


async def test_context_entry_errors_are_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock()
    client.__aenter__ = AsyncMock(side_effect=RuntimeError("INERT_CONTEXT_ENTRY_FAILURE"))
    monkeypatch.setattr(mongodb, "AsyncMongoClient", MagicMock(return_value=client))
    fixture = mongodb.db.__wrapped__(
        mongodb.MongoServer("INERT_ACCEPTED_CONFIGURATION"), mongodb.Commands()
    )
    with pytest.raises(RuntimeError, match="INERT_CONTEXT_ENTRY_FAILURE"):
        await anext(fixture)

"""
    )
    result = pytester.runpytest_subprocess("-q")
    result.assert_outcomes(passed=4)
