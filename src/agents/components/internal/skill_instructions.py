"""Render Full and Compact discovery instructions from the bound catalog."""

from __future__ import annotations

from collections.abc import Mapping

from ..skill import Skill


def render_catalog(catalog: Mapping[str, Skill], *, compact: bool) -> tuple[str, str]:
    """Return the initial instructions and the full listing shared with list_skills."""
    names = sorted(catalog)
    listing = "\n".join(f"- {key}: {catalog[key].description}" for key in names)

    # TODO: Test lighter catalog labels and reader names separately from the activation guidance.
    # Reduce false activations without hurting recall, task success or input budgets across models.
    instructions = "## Direct skills\n"
    if compact:
        # TODO: Measure catalog overflow and retrieval quality before automatically switching modes.
        instructions += (
            "Call read_skill with the exact listed name when a procedure applies. "
            "Use list_skills to inspect descriptions before guessing from a name. "
            "Match the requested task, not a passing mention. "
            "If the task itself is ambiguous, ask first. "
            "Follow the selected procedure within the agent's instructions and permissions.\n"
            + ", ".join(names)
        )
    else:
        instructions += (
            "If several skills fit different interpretations of the request and context "
            "does not resolve which one the user means, ask before calling read_skill.\n"
            "When the user requests a skill or a description matches their task, "
            "call read_skill with the exact listed name and follow the procedure "
            "within the agent's instructions and permissions.\n" + listing
        )
    return instructions, listing
