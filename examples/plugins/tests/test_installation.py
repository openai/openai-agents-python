"""Check the dependency contracts of the four installed example wheels."""

from importlib.metadata import requires, version

import pytest
from packaging.requirements import Requirement


@pytest.mark.parametrize(
    "distribution",
    [
        "openai-agents-tool-cache",
        "agents-example-lookup",
        "agents-example-turn-note",
        "agents-example-redactor",
    ],
)
def test_sdk_dependency_excludes_the_build_without_plugins(distribution: str) -> None:
    dependencies = (Requirement(line) for line in requires(distribution) or ())
    (sdk,) = (dep for dep in dependencies if dep.name == "openai-agents")
    assert version("openai-agents") in sdk.specifier
    assert "0.28.0" not in sdk.specifier
