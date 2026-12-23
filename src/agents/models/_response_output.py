"""Bridge a replayable Responses item missing from some client output unions."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, TypeAlias

from openai.types import responses
from openai.types.responses import ResponseOutputItem
from pydantic import BaseModel

from ..exceptions import ModelBehaviorError


def reject_reasoning_update(item: Mapping[str, object]) -> None:
    if item.get("type") == "configuration_update" and item.get("reasoning") is not None:
        raise ModelBehaviorError("Only the application can change reasoning or renew a deadline.")


def configuration_update(item: object) -> responses.ResponseConfigurationUpdateItem | None:
    """Decode a provider format echo that some clients omit from the output union."""
    cls: type[responses.ResponseConfigurationUpdateItem] | None = getattr(
        responses, "ResponseConfigurationUpdateItem", None
    )
    if cls is None:
        return None
    if isinstance(item, cls):
        return item
    if isinstance(item, Mapping):
        if item.get("type") != "configuration_update":
            return None
        payload = item
    elif isinstance(item, BaseModel) and getattr(item, "type", None) == "configuration_update":
        payload = item.model_dump(exclude_unset=True, by_alias=True)
    else:
        return None
    return cls.model_validate(payload)


if TYPE_CHECKING or hasattr(responses, "ResponseConfigurationUpdateItem"):
    ModelOutputItem: TypeAlias = ResponseOutputItem | responses.ResponseConfigurationUpdateItem
else:
    ModelOutputItem = ResponseOutputItem
