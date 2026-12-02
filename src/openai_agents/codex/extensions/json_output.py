"""JSON Schema checks for application acceptance of settled text."""

import json
import math
import re
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from typing import Any

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from jsonschema.exceptions import SchemaError  # type: ignore[import-untyped]
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Non-finite JSON number")
    return value


def _reject_constant(_text: str) -> Any:
    raise ValueError("Non-standard JSON constant")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, child in pairs:
        if key in value:
            raise ValueError("Duplicate JSON member")
        value[key] = child
    return value


def json_schema_check(schema: dict[str, Any] | bool) -> Callable[[str], Awaitable[bool]]:
    """Create a reusable Draft 2020-12 check for accept_output(..., check=...).

    The check copies and validates the trusted application schema at construction.
    Unsupported dialects and the pattern and patternProperties keywords raise
    ValueError. You can still use these names as data fields. Both $ref and
    $dynamicRef must point to a direct local definition (#/$defs/name). The name
    cannot contain a slash or percent sign. The check never fetches remote resources.

    Return an async callback that returns False for invalid JSON, duplicate object
    members, non-finite numbers, schema violations, or unresolved references.
    Optional properties remain optional. Defaults and formats are annotations only.
    The check neither changes the text nor reports its contents.

    The application owns acceptance and any further attempts. This check does not
    configure decoding or retry rejected output.
    """
    schema = deepcopy(schema)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise ValueError("Invalid JSON Schema") from None
    subschemas: list[Mapping[str, Any] | bool] = [schema]
    while subschemas:
        contents = subschemas.pop()
        if isinstance(contents, Mapping):
            if contents.get("$schema", "https://json-schema.org/draft/2020-12/schema") != (
                "https://json-schema.org/draft/2020-12/schema"
            ):
                raise ValueError("Only JSON Schema Draft 2020-12 is supported")
            if "pattern" in contents or "patternProperties" in contents:
                raise ValueError("JSON Schema pattern and patternProperties are unsupported")
            for keyword in ("$ref", "$dynamicRef"):
                if keyword in contents and not re.fullmatch(r"#/\$defs/[^/%]+", contents[keyword]):
                    raise ValueError(
                        "JSON Schema references must target a direct local $defs entry"
                    )
        subschemas.extend(DRAFT202012.subresources_of(contents))
    validator = Draft202012Validator(schema, registry=Registry())

    async def check(text: str) -> bool:
        try:
            instance = json.loads(
                text,
                parse_float=_finite_float,
                parse_constant=_reject_constant,
                object_pairs_hook=_unique_object,
            )
            return validator.is_valid(instance)  # type: ignore[no-any-return]
        except (ValueError, RecursionError, OverflowError, Unresolvable):
            return False

    return check
