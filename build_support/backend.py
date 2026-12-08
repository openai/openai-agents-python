"""Delegate to Maturin after assembling the Python sources for the requested distribution."""

from __future__ import annotations

from typing import Any

import maturin
from classic import REQUIREMENT, missing_files, prepare
from maturin import (
    prepare_metadata_for_build_editable as prepare_metadata_for_build_editable,
    prepare_metadata_for_build_wheel as prepare_metadata_for_build_wheel,
)


def _classic_requirement() -> list[str]:
    return [REQUIREMENT] if missing_files() else []


def get_requires_for_build_wheel(config_settings: dict[str, Any] | None = None) -> list[str]:
    return maturin.get_requires_for_build_wheel(config_settings) + _classic_requirement()


get_requires_for_build_editable = get_requires_for_build_wheel


def get_requires_for_build_sdist(config_settings: dict[str, Any] | None = None) -> list[str]:
    return maturin.get_requires_for_build_sdist(config_settings) + _classic_requirement()


def build_wheel(*args: Any, **kwargs: Any) -> str:
    prepare()
    return maturin.build_wheel(*args, **kwargs)


def build_editable(*args: Any, **kwargs: Any) -> str:
    prepare()
    return maturin.build_editable(*args, **kwargs)


def build_sdist(*args: Any, **kwargs: Any) -> str:
    prepare()
    return maturin.build_sdist(*args, **kwargs)
