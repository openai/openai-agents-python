"""Use the installed SDK with only synthetic prompts and local simulated order lookups."""

import json
import os

import pytest

from integration_tests._skill_eval import Case, evaluate
from integration_tests._skill_panel import Trial, assignments

pytestmark = pytest.mark.core


@pytest.mark.nightly
async def test_explicit_skill_reaches_the_model_before_lookup(integration_model: str) -> None:
    case = Case(
        "explicit",
        "Use shipping:status to check my delivery.",
        "shipping:status",
        "S38",
        "in_transit",
    )
    row = await evaluate(case, "full", integration_model)
    assert row["procedure"] and row["outcome"], row


PANEL = os.environ.get("OPENAI_AGENTS_SKILL_PANEL", "standard")


@pytest.mark.manual
@pytest.mark.parametrize("trial", assignments(PANEL), ids=lambda trial: trial.id)
async def test_skill_measurement(
    trial: Trial, integration_model: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # Preserve every measurement, including incorrect choices. A single draw is not a quality gate.
    row = await evaluate(
        trial.case,
        trial.catalog,
        integration_model,
        variant=trial.variant,
        expanded=trial.expanded,
    )
    row.update(model=integration_model, panel=PANEL, attempt=trial.attempt)
    with capsys.disabled():
        print("skill-eval", json.dumps(row), flush=True)
    assert row["usage_complete"], row
