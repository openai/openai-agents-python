from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping as _Mapping
from typing import Any, TypeVar as _TypeVar, cast


class _DictLike:
    def __getitem__(self, key: str) -> Any:
        if key in self._field_names():
            return getattr(self, key)
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        if key in self._field_names():
            return getattr(self, key)
        return default

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        return key in self._field_names()

    def keys(self) -> Iterable[str]:
        return iter(self._field_names())

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(cast(Any, self))

    def _field_names(self) -> list[str]:
        return [field.name for field in dataclasses.fields(cast(Any, self))]


_OptionsT = _TypeVar("_OptionsT")


def _coerce_options(
    options: _OptionsT | _Mapping[str, Any] | None,
    options_type: type[_OptionsT],
) -> _OptionsT | None:
    if options is None or isinstance(options, options_type):
        return options
    from openai_agents.classic.exceptions import UserError

    name = options_type.__name__
    if not isinstance(options, _Mapping):
        raise UserError(f"{name} must be a {name} or a mapping.")
    allowed = {field.name for field in dataclasses.fields(cast(Any, options_type))}
    unknown = set(options.keys()) - allowed
    if unknown:
        raise UserError(f"Unknown {name} field(s): {sorted(unknown)}")
    return options_type(**dict(options))
