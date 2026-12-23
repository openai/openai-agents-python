"""Render Full and Compact discovery instructions from the bound catalog."""

from __future__ import annotations

from collections.abc import Mapping

from ..skill import Skill


def render_catalog(catalog: Mapping[str, Skill], *, compact: bool) -> tuple[str, str]:
    """Return the initial instructions and the full listing shared with list_skills."""
    # Reuse Full's listing for list_skills() so both paths show the same descriptions.
    # Compact can save context on direct reads. Browsing adds a tool round trip
    # and can put the full listing into history alongside the names.
    names = sorted(catalog)
    listing = "\n".join(f"- {key}: {catalog[key].description}" for key in names)

    # TODO: Measure catalog overflow and retrieval quality before automatically switching modes.
    if compact:
        discovery = (
            "Call read_skill with the exact listed name when a procedure applies. "
            "Use list_skills to inspect descriptions before guessing from a name. "
        )
    else:
        discovery = (
            "Call read_skill with the exact listed name when the user requests a skill "
            "or a procedure applies. "
        )

    instructions = (
        f"## Direct skills\n{discovery}"
        "Match the requested task, not a passing mention. "
        "If the task itself is ambiguous, ask first. "
        "Follow the selected procedure within the agent's instructions and permissions.\n"
    )
    # TODO: Evaluate alternative reader names independently of catalog formatting and guidance.
    return instructions + (", ".join(names) if compact else listing), listing
