"""Calibrate the same scorer used for real models without making provider requests."""

import pytest

from agents.testing import ScriptedModel, assistant_message, function_call
from integration_tests._skill_eval import Catalog, cases, evaluate, selection_skills


def test_paired_fixtures_have_valid_targets() -> None:
    skills = selection_skills()
    names = {s.name for s in skills}
    selection = cases("selection")
    assert len(names) == len(skills) == 39
    assert len(selection) == 29 and len(cases("support")) == 15
    assert {case.target for case in selection} - {None} <= names
    assert sum(not c.target for c in selection if c.name.endswith("-en")) == 6
    assert sum(not c.target for c in selection if c.name.endswith("-ja")) == 2


def read(name: str):
    return function_call("read_skill", {"skill_name": name}, call_id="read")


@pytest.mark.parametrize("catalog", ["full", "compact"])
async def test_browse_is_neutral_and_stopping_does_not_imply_delivery(catalog: Catalog) -> None:
    browse = [[function_call("list_skills", {}, call_id="list")]] if catalog == "compact" else []
    model = ScriptedModel([*browse, [read("gh-fix-ci")]])
    row = await evaluate(cases("selection")[0], catalog, model)
    assert row["first_correct"] and row["target_read"] and not row["delivered"]
    assert row["browses"] == len(browse)
    prompt = model.calls[0].system_instructions or ""
    assert ("Diagnose and repair" in prompt) == (catalog == "full")
    assert "read_skill with the exact listed name" in prompt
    assert "Match the requested task, not a passing mention" in prompt
    assert "ambiguous, ask first" in prompt
    assert "Follow the selected procedure within the agent's instructions and permissions" in prompt
    assert ("list_skills" in prompt) == (catalog == "compact")
    if catalog == "full":
        assert "when the user requests a skill or a procedure applies" in prompt
    assert "Selected gh-fix-ci." not in prompt
    assert prompt.count("gh-fix-ci") == 1
    # Bound initial growth on the fixed fixture without a tokenizer or external vocabulary.
    assert len(prompt) < (1400 if browse else 3400)


@pytest.mark.parametrize("unwanted", [False, True])
async def test_negative_counts_even_an_unsuccessful_read(unwanted: bool) -> None:
    reply = read("missing") if unwanted else assistant_message("The slope is constant.")
    model = ScriptedModel([[reply]])
    case = cases("selection")[-1]
    row = await evaluate(case, "full", model)
    assert model.calls[0].input == [{"role": "user", "content": case.prompt}]
    assert (model.calls[0].system_instructions or "").startswith("## Direct skills")
    assert row["abstained"] == row["first_correct"] == (not unwanted)


@pytest.mark.parametrize("order", ["before", "parallel", "missing", "recovered"])
async def test_correct_answer_does_not_prove_procedure_compliance(order: str) -> None:
    choose = read("returns:status")
    action = function_call("lookup", {"route": "R72"}, call_id="lookup")
    steps = {
        "before": [[choose], [action]],
        "parallel": [[choose, action]],
        "missing": [[action]],
        "recovered": [
            [function_call("read_skill", {"skill_name": "status"}, call_id="ambiguous")],
            [choose],
            [action],
        ],
    }
    model = ScriptedModel([*steps[order], [assistant_message("pending")]])
    row = await evaluate(cases("support")[1], "full", model)
    assert row["outcome"]
    assert row["first_correct"] == (order in ("before", "parallel"))
    assert row["delivered"] == (order != "missing")
    assert row["procedure"] == (order == "before")


@pytest.mark.parametrize(
    ("route", "answer", "procedure"),
    [("S38", "pending", False), ("R72", "in_transit", True)],
)
async def test_wrong_route_and_wrong_answer_fail_independently(
    route: str, answer: str, procedure: bool
) -> None:
    model = ScriptedModel(
        [
            [read("returns:status")],
            [function_call("lookup", {"route": route}, call_id="service")],
            [assistant_message(answer)],
        ]
    )
    row = await evaluate(cases("support")[1], "full", model)
    assert row["delivered"] and row["procedure"] is procedure
    assert not row["outcome"]


async def test_exhausted_browsing_is_a_failure_with_usage() -> None:
    from agents.testing import ModelStep
    from agents.usage import Usage

    model = ScriptedModel(
        [
            ModelStep(
                output=[function_call("list_skills", {}, call_id=f"list-{i}")],
                usage=Usage(requests=1, input_tokens=21, output_tokens=4, total_tokens=25),
            )
            for i in range(3)
        ]
    )
    row = await evaluate(cases("selection")[-1], "compact", model)
    assert row["exhausted"] and not row["abstained"] and not row["first_correct"]
    assert row["usage_complete"]
    assert row["requests"] == row["browses"] == 3
    assert (row["input_tokens"], row["output_tokens"]) == (63, 12)


@pytest.mark.parametrize("catalog", ["full", "compact"])
async def test_candidate_preserves_task_catalog_and_tools(catalog: Catalog) -> None:
    sdk = ScriptedModel([[assistant_message("Please clarify.")]])
    challenger = ScriptedModel([[assistant_message("Please clarify.")]])
    case = cases("selection")[-1]
    await evaluate(case, catalog, sdk)
    await evaluate(case, catalog, challenger, variant="intent")
    old, new = sdk.calls[0], challenger.calls[0]
    assert old.input == new.input
    assert [t.name for t in old.tools] == [t.name for t in new.tools]
    old_text = old.system_instructions or ""
    new_text = new.system_instructions or ""
    assert "Match the action" in new_text and "Match the action" not in old_text
    assert old_text.partition("## Direct skills")[0] == new_text.partition("## Direct skills")[0]
    count = 39 if catalog == "full" else 1
    assert new_text.splitlines()[-count:] == old_text.splitlines()[-count:]


def test_transfer_covers_all_services_and_targeted_japanese_requests() -> None:
    from integration_tests._skill_eval import service_catalog

    services, routes = service_catalog()
    panel = cases("transfer")
    assert len(services) == 12
    assert len(panel) == 105
    assert len({case.prompt for case in panel}) == len(panel)
    assert not {s.name for s in selection_skills()}.intersection(services)
    english = [c for c in panel if c.name.endswith("-en")]
    japanese = [c for c in panel if c.name.endswith("-ja")]
    assert sum(c.target is None for c in english) == 60
    assert {c.target for c in english if c.target} == set(services)
    assert len(japanese) == 9
    assert {c.category for c in japanese} >= {"explicit", "ambiguous", "missing", "editing"}
    for case in panel:
        if case.route:
            assert case.target is not None
            assert case.route in services[case.target].markdown
            assert routes[case.route] == case.answer


@pytest.mark.parametrize("expanded", [False, True])
@pytest.mark.parametrize("catalog", ["full", "compact"])
async def test_transfer_uses_real_qualified_lookup_before_action(
    expanded: bool, catalog: Catalog
) -> None:
    model = ScriptedModel(
        [
            [read("library:status")],
            [function_call("lookup", {"route": "B17"}, call_id="service")],
            [assistant_message("ready")],
        ]
    )
    row = await evaluate(cases("transfer")[0], catalog, model, variant="intent", expanded=expanded)
    assert row["procedure"] and row["outcome"] and row["first_correct"]
    assert row["catalog_size"] == (51 if expanded else 12)
    prompt = model.calls[0].system_instructions or ""
    assert "B17" not in prompt and "library:status" in prompt
    assert ("sentry" in prompt) is expanded


async def test_one_unmetered_response_preserves_success_but_flags_partial_cost() -> None:
    from agents.testing import ModelStep
    from agents.usage import Usage

    model = ScriptedModel(
        [
            ModelStep(
                output=[read("policy")],
                usage=Usage(requests=1, input_tokens=21, output_tokens=4, total_tokens=25),
            ),
            ModelStep(output=[assistant_message("ineligible")], usage=Usage(requests=1)),
        ]
    )
    row = await evaluate(cases("support")[0], "full", model)
    assert row["outcome"] and row["procedure"]
    assert row["requests"] == 2 and not row["usage_complete"]
    assert (row["input_tokens"], row["output_tokens"]) == (21, 4)
