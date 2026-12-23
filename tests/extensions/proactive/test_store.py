from datetime import datetime, timezone
from pathlib import Path

import pytest

from agents.extensions.proactive._store import Store
from agents.extensions.proactive.types import Conflict, MemoryEdit, Scope


def test_preference_correction_survives_restart_without_crossing_tenants(
    tmp_path: Path,
) -> None:
    path = tmp_path / "assistant.sqlite"
    user = Scope(tenant="north", user="sam", case="trip")
    other = Scope(tenant="south", user="sam", case="trip")

    def clock() -> datetime:
        return datetime(2027, 1, 1, tzinfo=timezone.utc)

    before = Store(path, clock, 30).set_memory(
        user, MemoryEdit(key="seat", value="aisle"), "booking", expected_revision=0
    )
    store = Store(path, clock, 30)
    assert store.profile(user) == before
    assert store.profile(other).notes == {}
    store.set_memory(user, MemoryEdit(key="seat", value="window"), "correction", before.revision)
    with pytest.raises(Conflict):
        Store(path, clock, 30).set_memory(
            user, MemoryEdit(key="seat", value=None), "stale-request", before.revision
        )
    assert store.profile(user).notes["seat"].value == "window"
