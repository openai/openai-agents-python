"""Measure the xdist workers and the separate serial tests, leaving the controller out."""

import os

import coverage
import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker and not os.environ.get("AGENTS_COVERAGE_SERIAL"):
        return

    # Start before tests/conftest.py imports the SDK.
    name = worker or "serial"
    cov = coverage.Coverage(data_suffix=name, context=name)
    cov.start()

    def save() -> None:
        cov.stop()
        cov.save()

    early_config.add_cleanup(save)
