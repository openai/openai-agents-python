"""Fixed assignments shared by manual live tests and the offline scorecard."""

from __future__ import annotations

import random
from dataclasses import dataclass

from ._skill_eval import Case, Catalog, Variant, cases

PANELS = ("standard", "dev", "transfer", "repeat", "scale")


@dataclass(frozen=True)
class Trial:
    case: Case
    catalog: Catalog
    variant: Variant
    attempt: int
    expanded: bool

    @property
    def id(self) -> str:
        return f"{self.case.name}-{self.catalog}-{self.variant}-{self.attempt}"


def assignments(panel: str) -> list[Trial]:
    if panel not in PANELS:
        raise ValueError(f"Choose one of {PANELS} for OPENAI_AGENTS_SKILL_PANEL.")
    samples = (
        cases("selection") + cases("support") if panel in ("standard", "dev") else cases("transfer")
    )
    if panel in ("repeat", "scale"):
        # Take one family per six, rotating the offset to cover different service types.
        families = {f"transfer-{1 + 6 * i + i % 6:02}" for i in range(16)}
        samples = [case for case in samples if case.name.rsplit("-", 1)[0] in families]
    attempts = (2, 3) if panel == "repeat" else (1,)
    blocks = [(case, attempt) for case in samples for attempt in attempts]
    arms: list[tuple[Catalog, Variant]] = [("full", "sdk"), ("compact", "sdk")]
    if panel != "standard":
        arms.extend([("full", "intent"), ("compact", "intent")])
    rng = random.Random(6324)
    rng.shuffle(blocks)
    return [
        Trial(case, catalog, variant, attempt, panel == "scale")
        for case, attempt in blocks
        for catalog, variant in rng.sample(arms, len(arms))
    ]
