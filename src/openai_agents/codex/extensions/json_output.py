"""JSON Schema checks for application acceptance of settled text."""

import json
import math
import re
from collections.abc import Awaitable, Callable, Mapping
from decimal import Decimal
from fractions import Fraction
from typing import Any

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from jsonschema.exceptions import SchemaError  # type: ignore[import-untyped]
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012


def _exact_number(text: str) -> int | Fraction:
    # Check the range before expanding an exponent into a numerator or denominator.
    if len(text) > 1024:
        raise ValueError("JSON number exceeds the length limit")
    decimal = Decimal(text)
    if decimal.is_zero():
        return 0
    approximate = float(decimal)
    if not approximate or not math.isfinite(approximate):
        raise ValueError("JSON number outside the supported range")
    value = Fraction(decimal)
    return value.numerator if value.denominator == 1 else value


def _reject_constant(_text: str) -> Any:
    raise ValueError("Non-standard JSON constant")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, child in pairs:
        if key in value:
            raise ValueError("Duplicate JSON member")
        value[key] = child
    return value


def _schema_cost(schema: dict[str, Any] | bool) -> int:
    definitions = schema.get("$defs", {}) if isinstance(schema, dict) else {}
    cost = 0

    def visit(node: Mapping[str, Any] | bool, depth: int) -> None:
        nonlocal cost
        cost += 1
        if isinstance(node, Mapping):
            cost += len(node.get("enum", ())) + len(node.get("required", ()))
            cost += sum(1 + len(names) for names in node.get("dependentRequired", {}).values())
        if depth > 24 or cost > 512:
            raise ValueError("JSON Schema exceeds the expansion limit")
        if isinstance(node, bool):
            return
        if "$schema" in node and node["$schema"] != "https://json-schema.org/draft/2020-12/schema":
            raise ValueError("Only JSON Schema Draft 2020-12 is supported")
        if node is not schema and "$id" in node:
            raise ValueError("Nested JSON Schema resources are unsupported")
        if node.get("uniqueItems"):
            raise ValueError("JSON Schema uniqueItems is unsupported")
        for key in ("pattern", "patternProperties", "unevaluatedItems", "unevaluatedProperties"):
            if key in node:
                raise ValueError(f"Unsupported JSON Schema keyword: {key}")
        # Count each use of a definition, including repeated paths through alternatives.
        for key in ("$ref", "$dynamicRef"):
            if key in node:
                match = re.fullmatch(r"#/\$defs/([\w.-]+)", node[key])
                if match is None:
                    raise ValueError(
                        "JSON Schema references must target a direct local $defs entry"
                    )
                if match[1] in definitions:
                    visit(definitions[match[1]], depth + 1)
        for child in DRAFT202012.subresources_of(node):
            visit(child, depth + 1)

    visit(schema, 0)
    return cost


def _instance_size(value: Any, depth: int = 0) -> int:
    if depth > 32:
        raise ValueError("JSON exceeds the depth limit")
    if isinstance(value, dict):
        return 1 + len(value) + sum(_instance_size(child, depth + 1) for child in value.values())
    if isinstance(value, list):
        return 1 + sum(_instance_size(child, depth + 1) for child in value)
    return 1


def json_schema_check(schema: dict[str, Any] | bool) -> Callable[[str], Awaitable[bool]]:
    """Create a reusable Draft 2020-12 check for accept_output(..., check=...).

    The check copies and validates the trusted application schema at construction.
    Unsupported schemas raise ValueError. Use only direct, nonrecursive local
    references (#/$defs/name) for $ref and $dynamicRef. Names can contain letters,
    digits, dots, hyphens and underscores. The check never fetches remote resources.
    It rejects nested $id, pattern, patternProperties, uniqueItems set to true,
    unevaluatedItems and unevaluatedProperties. Field names can still use these words.

    The expanded schema allows 24 levels and 512 entries. Each use of a definition,
    enum value and required or dependent name counts toward the limit. Input allows
    65,536 characters, 32 levels and 2,048 values including keys. The product of
    schema entries and input values cannot exceed 32,768.

    Numeric checks use exact arithmetic. Fractional and exponent-form numbers allow
    up to 1,024 characters. Nonzero values in those forms must convert to a finite,
    nonzero float.

    Return an async callback that returns False for invalid JSON, duplicate object
    members, values outside the limits, schema violations or unresolved references.
    Optional properties remain optional. Defaults and formats are annotations only.
    The check neither changes the text nor reports its contents.

    The application owns acceptance and any further attempts. This check does not
    configure decoding or retry rejected output.
    """
    schema = json.loads(json.dumps(schema, allow_nan=False), parse_float=_exact_number)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise ValueError("Invalid JSON Schema") from None
    cost = _schema_cost(schema)
    validator = Draft202012Validator(schema, registry=Registry())

    async def check(text: str) -> bool:
        if len(text) > 65_536:
            return False
        try:
            instance = json.loads(
                text,
                parse_float=_exact_number,
                parse_constant=_reject_constant,
                object_pairs_hook=_unique_object,
            )
            size = _instance_size(instance)
            if size > 2048 or size * cost > 32_768:
                return False
            return validator.is_valid(instance)  # type: ignore[no-any-return]
        except (ValueError, RecursionError, ArithmeticError, Unresolvable):
            return False

    return check
