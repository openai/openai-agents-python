"""The ordered assistant parts of a privately held model response."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from functools import cache
from types import MappingProxyType
from typing import Annotated, Any, Literal, NamedTuple

from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputItem,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
)
from pydantic import BaseModel, Field, TypeAdapter


class ResponsePart(NamedTuple):
    """One text or refusal part, with zero-based output-item and content-part indices.

    Each annotation is a read-only mapping with the native Responses citation fields.
    Checks can, for example, veto publication of a private URL or source title.
    """

    output_index: int
    content_index: int
    kind: Literal["output_text", "refusal"]
    text: str
    annotations: tuple[Mapping[str, str | int], ...] = ()

    def __repr__(self) -> str:
        return (
            f"ResponsePart(output_index={self.output_index}, "
            f"content_index={self.content_index}, kind={self.kind!r})"
        )


@cache
def _output_schema() -> TypeAdapter[ResponseOutputItem]:
    return TypeAdapter(Annotated[ResponseOutputItem, Field(discriminator="type")])


_CITATION_FIELDS = {
    "file_citation": ("file_id", "filename", "index"),
    "url_citation": ("url", "title", "start_index", "end_index"),
    "container_file_citation": ("container_id", "file_id", "filename", "start_index", "end_index"),
    "file_path": ("file_id", "index"),
}


def _fields(value: BaseModel, *names: str) -> dict[str, Any]:
    # Client upgrades can turn vendor extensions into declared fields. Neither
    # should expand what gets published without going through the reply checks.
    return value.model_dump(
        include={"type", *names}, by_alias=True, exclude_unset=True, warnings=False
    )


def _part_payload(part: ResponseOutputText | ResponseOutputRefusal) -> dict[str, Any]:
    if part.type == "refusal":
        return _fields(part, "refusal")
    if part.type != "output_text" or not isinstance(part.annotations, list):
        raise ValueError("Unsupported reply part.")
    return {
        **_fields(part, "text"),
        "annotations": [_fields(a, *_CITATION_FIELDS[a.type]) for a in part.annotations],
    }


def _item_payload(item: ResponseOutputItem, tool_types: frozenset[str]) -> dict[str, Any]:
    if item.type == "message":
        if not isinstance(item.content, list):
            raise ValueError("Expected ordered message content.")
        return {
            **_fields(item, "id", "role", "status", "phase"),
            "content": [_part_payload(p) for p in item.content],
        }
    if item.type == "reasoning":
        return {**_fields(item, "id", "status", "encrypted_content"), "summary": []}
    if item.type == "compaction":
        return _fields(item, "id", "created_by", "encrypted_content")
    if item.type in tool_types:
        return item.model_dump(by_alias=True, exclude_unset=True, warnings=False)
    raise ValueError("Unsupported response item.")


def project_output(
    output: list[ResponseOutputItem], *, tool_types: frozenset[str]
) -> list[ResponseOutputItem]:
    """Make the copy used for delivery. Never publish the provider's original objects."""
    if not isinstance(output, list):
        raise ValueError("The response has no ordered output.")
    projected: list[ResponseOutputItem] = []
    for raw in output:
        # Revalidate the wire fields. Provider decoding can bypass model validation,
        # and extension fields can contain another copy of the original text.
        item = _output_schema().validate_python(
            _item_payload(raw, tool_types),
            strict=True,
            extra="ignore",
        )
        if type(raw) is not type(item):
            raise ValueError("The output item disagrees with its type tag.")
        if isinstance(item, ResponseOutputMessage | ResponseFunctionToolCall) and (
            item.status is not None and item.status != "completed"
        ):
            raise ValueError("The model returned an unfinished item.")
        projected.append(item)
    return projected


def _parts(
    output: list[ResponseOutputItem],
) -> Iterator[tuple[int, int, ResponseOutputText | ResponseOutputRefusal]]:
    for i, item in enumerate(output):
        if isinstance(item, ResponseOutputMessage):
            for j, part in enumerate(item.content):
                yield i, j, part


def response_parts(output: list[ResponseOutputItem]) -> tuple[ResponsePart, ...]:
    return tuple(
        ResponsePart(i, j, part.type, part.refusal)
        if isinstance(part, ResponseOutputRefusal)
        else ResponsePart(
            i,
            j,
            part.type,
            part.text,
            tuple(MappingProxyType(a.model_dump(exclude_unset=True)) for a in part.annotations),
        )
        for i, j, part in _parts(output)
    )


def _citations_still_apply(part: ResponseOutputText, edited: str) -> bool:
    if edited == part.text or not part.annotations:
        return True
    ascii_offsets = part.text.isascii() and edited.isascii()
    for annotation in part.annotations:
        if annotation.type == "file_path":
            # Its index addresses the list of files.
            continue
        if annotation.type == "file_citation":
            end = annotation.index
            if not 0 <= end <= min(len(part.text), len(edited)) or (
                edited[:end] != part.text[:end]
            ):
                return False
        else:
            start, end = annotation.start_index, annotation.end_index
            if not 0 <= start <= end < min(len(part.text), len(edited)):
                return False
            # With non-ASCII text, require an identical prefix so this comparison
            # does not depend on the provider's choice of character units.
            left = start if ascii_offsets else 0
            if edited[left : end + 1] != part.text[left : end + 1]:
                return False
    return True


def replace_parts(output: list[ResponseOutputItem], values: object) -> None:
    """Apply a filter result to the private copy, preserving part kinds and citations."""
    parts = list(_parts(output))
    if type(values) is not tuple or len(values) != len(parts):
        raise ValueError("Return a tuple with one string per part.")
    for (_, _, part), value in zip(parts, values, strict=True):
        if type(value) is not str:
            raise ValueError("Return a tuple with one string per part.")
        if isinstance(part, ResponseOutputRefusal):
            if bool(part.refusal) != bool(value):
                raise ValueError("An edit cannot add or remove a refusal.")
            part.refusal = value
        else:
            if not _citations_still_apply(part, value):
                raise ValueError("The edit would invalidate a citation.")
            part.text = value
