"""Bridge a replayable Responses item missing from some client output unions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, TypeAlias

from openai.types import responses
from openai.types.responses import ResponseOutputItem, ResponseOutputMessage
from pydantic import BeforeValidator


def normalize_output_item(item: Any) -> Any:
    # Some clients fall back to the first member of the output union for
    # configuration changes emitted after compaction. A message with no
    # content would reach message handling and lose the updated format.
    if (
        isinstance(item, ResponseOutputMessage)
        and getattr(item, "type", None) == "configuration_update"
    ):
        cls = getattr(responses, "ResponseConfigurationUpdateItem", None)
        if cls is not None:
            return cls.model_validate(item.model_dump(exclude_unset=True))
    return item


if TYPE_CHECKING or hasattr(responses, "ResponseConfigurationUpdateItem"):
    ModelOutputItem: TypeAlias = ResponseOutputItem | responses.ResponseConfigurationUpdateItem
else:
    ModelOutputItem = ResponseOutputItem

if TYPE_CHECKING:
    # Accept existing lists of client output items. Mutable lists are invariant.
    ModelResponseOutputs: TypeAlias = list[ResponseOutputItem] | list[ModelOutputItem]
elif hasattr(responses, "ResponseConfigurationUpdateItem"):
    ModelResponseOutputs = list[Annotated[ModelOutputItem, BeforeValidator(normalize_output_item)]]
else:
    ModelResponseOutputs = list[ResponseOutputItem]
