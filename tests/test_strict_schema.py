import copy
import json
from collections import OrderedDict

import pytest

from agents import FunctionTool
from agents.exceptions import UserError
from agents.strict_schema import ensure_strict_json_schema, resolve_ref


def _nested_object_schema(depth: int) -> dict[str, object]:
    root: dict[str, object] = {"type": "object", "properties": {}}
    current = root
    for _ in range(depth):
        child: dict[str, object] = {"type": "object", "properties": {}}
        properties = current["properties"]
        assert isinstance(properties, dict)
        properties["child"] = child
        current = child
    return root


def _chained_ref_schema(depth: int) -> dict[str, object]:
    definitions: dict[str, object] = {f"L{i}": {"$ref": f"#/$defs/L{i + 1}"} for i in range(depth)}
    definitions[f"L{depth}"] = {"type": "string"}
    return {
        "$defs": definitions,
        "type": "object",
        "properties": {"value": {"$ref": "#/$defs/L0", "description": "value"}},
    }


def test_empty_schema_has_additional_properties_false():
    strict_schema = ensure_strict_json_schema({})
    assert strict_schema["additionalProperties"] is False


def test_empty_schema_returns_fresh_copy():
    first = ensure_strict_json_schema({})
    first["additionalProperties"] = True
    first["properties"]["polluted"] = {"type": "string"}
    first["required"].append("polluted")

    second = ensure_strict_json_schema({})

    assert second is not first
    assert second == {
        "additionalProperties": False,
        "type": "object",
        "properties": {},
        "required": [],
    }
    assert second["properties"] is not first["properties"]
    assert second["required"] is not first["required"]


def test_non_dict_schema_errors():
    with pytest.raises(TypeError):
        ensure_strict_json_schema([])  # type: ignore


def test_deeply_nested_schema_is_rejected_before_recursive_conversion():
    with pytest.raises(UserError, match="too deeply nested"):
        ensure_strict_json_schema(_nested_object_schema(1_000))


def test_reasonably_nested_schema_remains_supported():
    schema = _nested_object_schema(10)

    result = ensure_strict_json_schema(schema)

    assert result["additionalProperties"] is False


def test_deeply_chained_refs_are_rejected_before_recursive_conversion():
    with pytest.raises(UserError, match="too deeply nested"):
        ensure_strict_json_schema(_chained_ref_schema(1_000))


def test_object_without_additional_properties():
    # When an object type schema has properties but no additionalProperties,
    # it should be added and the "required" list set from the property keys.
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    result = ensure_strict_json_schema(schema)
    assert result["type"] == "object"
    assert result["additionalProperties"] is False
    assert result["required"] == ["a"]
    # The inner property remains unchanged (no additionalProperties is added for non-object types)
    assert result["properties"]["a"] == {"type": "string"}


def test_open_object_rejection_is_opt_in():
    schema = {"type": "object", "properties": {}}

    result = ensure_strict_json_schema(schema.copy())

    assert result["additionalProperties"] is False
    with pytest.raises(UserError, match="permits undeclared properties"):
        ensure_strict_json_schema(schema.copy(), _reject_open_objects=True)


@pytest.mark.parametrize(
    ("ref", "definitions"),
    [
        ("#/$defs/value", {"value": {"type": "string"}}),
        ("#/$defs/a%20b", {"a b": {"type": "string"}}),
    ],
    ids=["ordinary", "percent-encoded"],
)
def test_open_object_rejection_rejects_preserved_pure_refs(ref, definitions):
    schema = {
        "$defs": definitions,
        "type": "object",
        "properties": {"value": {"$ref": ref}},
    }

    default_result = ensure_strict_json_schema(copy.deepcopy(schema))

    assert default_result["properties"]["value"] == {"$ref": ref}
    with pytest.raises(UserError, match="reference whose target was not validated"):
        ensure_strict_json_schema(copy.deepcopy(schema), _reject_open_objects=True)


def test_typeless_root_is_normalized_to_object():
    result = ensure_strict_json_schema({"properties": {"a": {"type": "string"}}})

    assert result == {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "additionalProperties": False,
        "required": ["a"],
    }


def test_nullable_object_root_errors():
    with pytest.raises(UserError, match="root of a strict JSON schema"):
        ensure_strict_json_schema(
            {"type": ["object", "null"], "properties": {"a": {"type": "string"}}}
        )


def test_open_map_root_errors():
    with pytest.raises(UserError):
        ensure_strict_json_schema({"additionalProperties": {"type": "string"}})


def test_nested_typeless_open_map_errors():
    with pytest.raises(UserError):
        ensure_strict_json_schema(
            {
                "type": "object",
                "properties": {
                    "metadata": {"additionalProperties": {"type": "string"}},
                },
            }
        )


@pytest.mark.parametrize("union_keyword", ["anyOf", "oneOf"])
def test_union_root_errors(union_keyword):
    with pytest.raises(UserError, match="root of a strict JSON schema"):
        ensure_strict_json_schema(
            {
                union_keyword: [
                    {"properties": {"a": {"type": "string"}}},
                    {"type": "null"},
                ]
            }
        )


@pytest.mark.parametrize(
    ("schema", "path"),
    [
        (
            {"type": "object", "properties": {"config": {"properties": {}}}},
            ("properties", "config"),
        ),
        (
            {"type": "array", "items": {"properties": {}}},
            ("items",),
        ),
        (
            {
                "type": "object",
                "properties": {"value": {"anyOf": [{"properties": {}}, {"type": "null"}]}},
            },
            ("properties", "value", "anyOf", 0),
        ),
    ],
    ids=["property", "array-item", "any-of"],
)
def test_nested_typeless_objects_get_additional_properties(schema, path):
    node = ensure_strict_json_schema(schema)
    for key in path:
        node = node[key]

    assert node["type"] == "object"
    assert node["additionalProperties"] is False


def test_nested_nullable_object_preserves_type_union():
    result = ensure_strict_json_schema(
        {
            "type": "object",
            "properties": {
                "config": {
                    "type": ["object", "null"],
                    "properties": {"key": {"type": "string"}},
                }
            },
        }
    )

    assert result["properties"]["config"] == {
        "type": ["object", "null"],
        "properties": {"key": {"type": "string"}},
        "additionalProperties": False,
        "required": ["key"],
    }


def test_object_with_true_additional_properties():
    # If additionalProperties is explicitly set to True for an object, a UserError should be raised.
    schema = {
        "type": "object",
        "properties": {"a": {"type": "number"}},
        "additionalProperties": True,
    }
    with pytest.raises(UserError):
        ensure_strict_json_schema(schema)


def test_typeless_object_with_additional_properties_errors():
    schema = {
        "properties": {"a": {"type": "number"}},
        "additionalProperties": True,
    }
    with pytest.raises(UserError):
        ensure_strict_json_schema(schema)


def test_explicit_non_object_with_properties_is_not_closed():
    schema = {
        "type": "string",
        "properties": {},
        "required": [],
        "additionalProperties": True,
    }

    assert ensure_strict_json_schema(schema) == {
        "type": "string",
        "properties": {},
        "required": [],
        "additionalProperties": True,
    }


def test_object_with_empty_dict_additional_properties():
    # OpenAPI/MCP schemas commonly use ``additionalProperties: {}`` to mean "allow anything".
    # That empty mapping is falsy in Python, but it is still non-strict and must be rejected.
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "additionalProperties": {},
    }
    with pytest.raises(UserError):
        ensure_strict_json_schema(schema)


def test_object_with_schema_additional_properties():
    # A non-empty additionalProperties schema is also non-strict and must be rejected.
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "additionalProperties": {"type": "string"},
    }
    with pytest.raises(UserError):
        ensure_strict_json_schema(schema)


def test_object_with_false_additional_properties_is_allowed():
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "additionalProperties": False,
    }
    result = ensure_strict_json_schema(schema)
    assert result["additionalProperties"] is False
    assert result["required"] == ["a"]


def test_array_items_processing_and_default_removal():
    # When processing an array, the items schema is processed recursively.
    # Also, any "default": None should be removed.
    schema = {
        "type": "array",
        "items": {"type": "number", "default": None},
    }
    result = ensure_strict_json_schema(schema)
    # "default" should be stripped from the items schema.
    assert "default" not in result["items"]
    assert result["items"]["type"] == "number"


def test_anyOf_processing():
    # Test that anyOf schemas are processed.
    schema = {
        "type": "object",
        "properties": {
            "value": {
                "anyOf": [
                    {"type": "object", "properties": {"a": {"type": "string"}}},
                    {"type": "number", "default": None},
                ]
            }
        },
    }
    result = ensure_strict_json_schema(schema)
    variants = result["properties"]["value"]["anyOf"]
    # For the first variant: object type should get additionalProperties and required keys set.
    variant0 = variants[0]
    assert variant0["type"] == "object"
    assert variant0["additionalProperties"] is False
    assert variant0["required"] == ["a"]

    # For the second variant: the "default": None should be removed.
    variant1 = variants[1]
    assert variant1["type"] == "number"
    assert "default" not in variant1


def test_allOf_single_entry_merging():
    # When an allOf list has a single entry, its content should be merged into the parent.
    schema = {
        "type": "object",
        "allOf": [{"properties": {"a": {"type": "boolean"}}}],
    }
    result = ensure_strict_json_schema(schema)
    # allOf should be removed and merged.
    assert "allOf" not in result
    # The object should now have additionalProperties set and required set.
    assert result["additionalProperties"] is False
    assert result["required"] == ["a"]
    assert "a" in result["properties"]
    assert result["properties"]["a"]["type"] == "boolean"


def test_allOf_single_ref_entry_merging():
    schema = {
        "$defs": {
            "Inner": {
                "type": "object",
                "properties": {"b": {"type": "string"}},
                "required": ["b"],
            },
            "Outer": {"$ref": "#/$defs/Inner"},
        },
        "type": "object",
        "allOf": [{"$ref": "#/$defs/Outer"}],
    }

    result = ensure_strict_json_schema(schema)

    assert "allOf" not in result
    assert "$ref" not in result
    assert result["type"] == "object"
    assert result["properties"] == {"b": {"type": "string"}}
    assert result["required"] == ["b"]
    assert result["additionalProperties"] is False


def test_allOf_single_ref_entry_preserves_annotated_aliases():
    schema = {
        "components": {
            "schemas": {
                "Inner": {
                    "type": "object",
                    "description": "inner",
                    "properties": {"value": {"type": "string"}},
                },
                "Outer": {
                    "$ref": "#/components/schemas/Inner",
                    "description": "outer",
                },
            }
        },
        "type": "object",
        "allOf": [
            {
                "$ref": "#/components/schemas/Outer",
                "title": "entry",
            }
        ],
    }

    result = ensure_strict_json_schema(schema)

    assert "$ref" not in result
    assert result["description"] == "outer"
    assert result["title"] == "entry"
    assert result["properties"] == {"value": {"type": "string"}}
    assert result["required"] == ["value"]
    assert result["additionalProperties"] is False


def test_allOf_single_ref_entry_rejects_overlapping_parent_constraints():
    schema = {
        "$defs": {
            "T": {
                "type": "object",
                "properties": {"inner": {"type": "string"}},
            }
        },
        "type": "object",
        "properties": {"outer": {"type": "string"}},
        "allOf": [{"$ref": "#/$defs/T", "description": "alias"}],
    }

    with pytest.raises(UserError, match="singleton `allOf`"):
        ensure_strict_json_schema(schema)


def test_nested_single_allOf_rejects_overlapping_parent_constraints():
    schema = {
        "$defs": {
            "T": {
                "type": "object",
                "properties": {"inner": {"type": "string"}},
            }
        },
        "type": "object",
        "properties": {"outer": {"type": "string"}},
        "allOf": [{"allOf": [{"$ref": "#/$defs/T"}]}],
    }

    with pytest.raises(UserError, match="singleton `allOf`"):
        ensure_strict_json_schema(schema)


@pytest.mark.parametrize(
    ("referenced_value", "parent_value"),
    [
        (1, True),
        ({"nested": [1]}, {"nested": [True]}),
    ],
    ids=["top-level", "nested"],
)
def test_allOf_single_ref_entry_rejects_json_distinct_equal_python_values(
    referenced_value, parent_value
):
    schema = {
        "$defs": {"T": {"const": referenced_value}},
        "const": parent_value,
        "allOf": [{"$ref": "#/$defs/T"}],
    }

    with pytest.raises(UserError, match="singleton `allOf`"):
        ensure_strict_json_schema(schema)


def test_allOf_single_ref_entry_accepts_equal_json_numbers():
    schema = {
        "$defs": {"T": {"const": 1}},
        "const": 1.0,
        "allOf": [{"$ref": "#/$defs/T"}],
    }

    result = ensure_strict_json_schema(schema)

    assert result["const"] == 1
    assert isinstance(result["const"], int)


def test_allOf_single_ref_entry_accepts_equal_mapping_subclasses():
    schema = {
        "$defs": {"T": {"const": OrderedDict([("nested", [1])])}},
        "const": {"nested": [1]},
        "allOf": [{"$ref": "#/$defs/T"}],
    }

    result = ensure_strict_json_schema(schema)

    assert result["const"] == {"nested": [1]}


def test_allOf_single_circular_ref_is_rejected():
    schema = {
        "$defs": {
            "A": {"$ref": "#/$defs/B"},
            "B": {"$ref": "#/$defs/A"},
        },
        "type": "object",
        "allOf": [{"$ref": "#/$defs/A"}],
    }

    with pytest.raises(UserError, match="circular"):
        ensure_strict_json_schema(schema)


def test_allOf_single_annotated_circular_ref_is_rejected():
    schema = {
        "components": {
            "schemas": {
                "A": {"$ref": "#/components/schemas/B", "description": "a"},
                "B": {"$ref": "#/components/schemas/A", "description": "b"},
            }
        },
        "type": "object",
        "allOf": [{"$ref": "#/components/schemas/A"}],
    }

    with pytest.raises(UserError, match="circular"):
        ensure_strict_json_schema(schema)


def test_allOf_single_ref_chain_spends_node_budget(monkeypatch):
    monkeypatch.setattr("agents.strict_schema._MAX_SCHEMA_NODES", 4)
    schema = {
        "components": {
            "schemas": {
                "A": {"$ref": "#/components/schemas/B"},
                "B": {"$ref": "#/components/schemas/C"},
                "C": {"type": "object", "properties": {}},
            }
        },
        "type": "object",
        "allOf": [{"$ref": "#/components/schemas/A"}],
    }

    with pytest.raises(UserError, match="too large"):
        ensure_strict_json_schema(schema)


def test_allOf_single_ref_rejects_nested_id_before_promoting_target():
    schema = {
        "$defs": {"T": {"type": "string"}},
        "contentSchema": {
            "$id": "https://example.test/nested",
            "$ref": "#/$defs/T",
        },
        "type": "object",
        "allOf": [{"$ref": "#/contentSchema"}],
    }

    with pytest.raises(UserError, match=r"nested `\$id`"):
        ensure_strict_json_schema(schema)


def test_allOf_single_ref_rejects_nested_id_owner_before_resolution():
    schema = {
        "$defs": {"T": {"type": "string"}},
        "type": "object",
        "properties": {
            "node": {
                "$id": "https://example.test/nested",
                "$defs": {"T": {"type": "integer"}},
                "allOf": [{"$ref": "#/$defs/T"}],
            }
        },
    }

    with pytest.raises(UserError, match=r"nested `\$id` resource"):
        ensure_strict_json_schema(schema)


def test_allOf_single_ref_rejects_descendant_nested_id_owner_before_resolution():
    schema = {
        "$defs": {"T": {"type": "string"}},
        "type": "object",
        "properties": {
            "node": {
                "$id": "https://example.test/nested",
                "$defs": {"T": {"type": "integer"}},
                "type": "object",
                "properties": {
                    "child": {
                        "allOf": [{"$ref": "#/$defs/T"}],
                    }
                },
            }
        },
    }

    with pytest.raises(UserError, match=r"nested `\$id` resource"):
        ensure_strict_json_schema(schema)


def test_allOf_single_ref_rejects_promoted_nested_id_with_descendant_ref():
    schema = {
        "$defs": {"T": {"type": "string"}},
        "contentSchema": {
            "$id": "https://example.test/nested",
            "$defs": {"T": {"type": "integer"}},
            "type": "object",
            "properties": {"value": {"$ref": "#/$defs/T"}},
        },
        "type": "object",
        "allOf": [{"$ref": "#/contentSchema"}],
    }

    with pytest.raises(UserError, match=r"nested `\$id` resource"):
        ensure_strict_json_schema(schema)


def test_allOf_single_ref_rejects_target_below_nested_id_resource():
    schema = {
        "$defs": {"T": {"type": "string"}},
        "contentSchema": {
            "$id": "https://example.test/nested",
            "$defs": {"T": {"type": "integer"}},
            "target": {"$ref": "#/$defs/T"},
        },
        "type": "object",
        "allOf": [{"$ref": "#/contentSchema/target"}],
    }

    with pytest.raises(UserError, match=r"nested `\$id` resource"):
        ensure_strict_json_schema(schema)


@pytest.mark.parametrize(
    ("container", "ref"),
    [
        ({"$defs": {"$id": {"type": "object", "properties": {}}}}, "#/$defs/$id"),
        (
            {"components": {"schemas": {"$id": {"type": "object", "properties": {}}}}},
            "#/components/schemas/$id",
        ),
    ],
    ids=["defs", "components-schemas"],
)
def test_allOf_single_ref_allows_id_as_schema_map_member_name(container, ref):
    schema = {
        **container,
        "type": "object",
        "allOf": [{"$ref": ref}],
    }

    result = ensure_strict_json_schema(schema)

    assert result["type"] == "object"
    assert result["properties"] == {}
    assert result["additionalProperties"] is False


def test_ref_allows_unrelated_id_definition_name():
    schema = {
        "$defs": {
            "$id": {"type": "integer"},
            "T": {"type": "string"},
        },
        "type": "object",
        "properties": {
            "value": {
                "$ref": "#/$defs/T",
                "description": "value",
            }
        },
    }

    result = ensure_strict_json_schema(schema)

    assert result["properties"]["value"] == {
        "type": "string",
        "description": "value",
    }


@pytest.mark.parametrize(
    ("definition_name", "ref_token"),
    [("a/b", "a~1b"), ("a~b", "a~0b"), ("a~1b", "a~01b")],
    ids=["slash", "tilde", "replacement-order"],
)
def test_allOf_single_ref_entry_decodes_json_pointer_tokens(definition_name, ref_token):
    schema = {
        "$defs": {
            definition_name: {
                "type": "object",
                "properties": {"value": {"type": "string"}},
            }
        },
        "type": "object",
        "allOf": [{"$ref": f"#/$defs/{ref_token}"}],
    }

    result = ensure_strict_json_schema(schema)

    assert result["properties"] == {"value": {"type": "string"}}
    assert result["required"] == ["value"]
    assert result["additionalProperties"] is False


@pytest.mark.parametrize("additional_properties", [True, {}], ids=["true", "schema"])
def test_allOf_single_entry_cannot_overwrite_strict_object(additional_properties):
    schema = {
        "properties": {"a": {"type": "string"}},
        "allOf": [{"additionalProperties": additional_properties}],
    }

    with pytest.raises(UserError):
        ensure_strict_json_schema(schema)


def test_default_removal_on_non_object():
    # Test that "default": None is stripped from schemas that are not objects.
    schema = {"type": "string", "default": None}
    result = ensure_strict_json_schema(schema)
    assert result["type"] == "string"
    assert "default" not in result


def test_ref_expansion():
    # Construct a schema with a definitions section and a property with a $ref.
    schema = {
        "definitions": {"refObj": {"type": "string", "default": None}},
        "type": "object",
        "properties": {"a": {"$ref": "#/definitions/refObj", "description": "desc"}},
    }
    result = ensure_strict_json_schema(schema)
    a_schema = result["properties"]["a"]
    # The $ref should be expanded so that the type is from the referenced definition,
    # the description from the original takes precedence, and default is removed.
    assert a_schema["type"] == "string"
    assert a_schema["description"] == "desc"
    assert "default" not in a_schema


def test_ref_no_expansion_when_alone():
    # If the schema only contains a $ref key, it should not be expanded.
    schema = {"$ref": "#/definitions/refObj"}
    result = ensure_strict_json_schema(schema)
    # Because there is only one key, the $ref remains unchanged.
    assert result == {"$ref": "#/definitions/refObj"}


def test_invalid_ref_format():
    # A $ref that does not start with "#/" should trigger a ValueError when resolved.
    schema = {"type": "object", "properties": {"a": {"$ref": "invalid", "description": "desc"}}}
    with pytest.raises(ValueError):
        ensure_strict_json_schema(schema)


def test_chained_ref_with_sibling_keys_is_resolved():
    # When a $ref points to a definition that is itself just a $ref (a chained alias),
    # and the original $ref has sibling keys (like "description"), the chain must be
    # fully resolved instead of silently dropping the inner $ref and losing the type.
    schema = {
        "$defs": {
            "Inner": {"type": "string"},
            "Outer": {"$ref": "#/$defs/Inner"},
        },
        "type": "object",
        "properties": {"a": {"$ref": "#/$defs/Outer", "description": "desc"}},
    }
    result = ensure_strict_json_schema(schema)
    a_schema = result["properties"]["a"]
    assert a_schema["type"] == "string"
    assert a_schema["description"] == "desc"
    assert "$ref" not in a_schema


def test_ref_expansion_bomb_is_rejected():
    # A $ref ladder where each level references the next twice expands exponentially
    # (2**N nodes) when inlined. Strict conversion must reject it with a UserError
    # instead of exhausting CPU and memory.
    depth = 30
    defs: dict[str, object] = {
        f"L{i}": {
            "type": "object",
            "properties": {
                "a": {"$ref": f"#/$defs/L{i + 1}", "title": "t"},
                "b": {"$ref": f"#/$defs/L{i + 1}", "title": "t"},
            },
        }
        for i in range(depth)
    }
    defs[f"L{depth}"] = {"type": "string"}
    schema = {
        "$defs": defs,
        "type": "object",
        "properties": {"root": {"$ref": "#/$defs/L0", "title": "t"}},
    }
    with pytest.raises(UserError):
        ensure_strict_json_schema(schema)


def test_ref_with_incompatible_sibling_is_rejected():
    # Parent-wins merging would silently discard the referenced constraints on `b`.
    schema = {
        "$defs": {
            "T": {
                "type": "object",
                "properties": {"b": {"type": "string"}},
                "required": ["b"],
            }
        },
        "type": "object",
        "properties": {
            "node": {
                "properties": {"a": {"type": "string"}},
                "required": ["a"],
                "$ref": "#/$defs/T",
            }
        },
    }

    with pytest.raises(UserError, match="incompatible sibling"):
        ensure_strict_json_schema(schema)


def test_ref_with_incompatible_type_sibling_is_rejected():
    schema = {
        "$defs": {
            "T": {
                "type": "object",
                "properties": {"b": {"type": "string"}},
                "required": ["b"],
            }
        },
        "type": "object",
        "properties": {"node": {"type": "string", "$ref": "#/$defs/T"}},
    }

    with pytest.raises(UserError, match="incompatible sibling"):
        ensure_strict_json_schema(schema)


def test_ref_with_single_all_of_sibling_is_rejected():
    schema = {
        "$defs": {
            "A": {"type": "string"},
            "B": {"type": "integer"},
        },
        "type": "object",
        "properties": {
            "node": {
                "$ref": "#/$defs/A",
                "allOf": [{"$ref": "#/$defs/B"}],
            }
        },
    }

    with pytest.raises(UserError, match="incompatible sibling"):
        ensure_strict_json_schema(schema)


def test_ref_with_validation_sibling_is_rejected():
    schema = {
        "$defs": {"T": {"type": "string"}},
        "type": "object",
        "properties": {"node": {"$ref": "#/$defs/T", "minLength": 1}},
    }

    with pytest.raises(UserError, match="incompatible sibling"):
        ensure_strict_json_schema(schema)


def test_ref_with_interacting_object_sibling_is_rejected():
    schema = {
        "$defs": {
            "T": {
                "type": "object",
                "properties": {"b": {"type": "string"}},
                "required": ["b"],
                "additionalProperties": False,
            }
        },
        "type": "object",
        "properties": {
            "node": {
                "$ref": "#/$defs/T",
                "additionalProperties": False,
            }
        },
    }

    with pytest.raises(UserError, match="incompatible sibling"):
        ensure_strict_json_schema(schema)


def test_ref_with_annotation_sibling_is_still_expanded():
    # Annotation-only siblings (description/title/... ) do not constrain the accepted
    # values, so a `$ref` carrying them must keep expanding into the referent.
    schema = {
        "$defs": {
            "T": {
                "type": "object",
                "properties": {"b": {"type": "string"}},
                "required": ["b"],
            }
        },
        "type": "object",
        "properties": {
            "node": {
                "contentMediaType": "application/json",
                "description": "a node",
                "title": "Node",
                "$ref": "#/$defs/T",
            }
        },
    }

    result = ensure_strict_json_schema(schema)
    node = result["properties"]["node"]
    assert node["type"] == "object"
    assert node["properties"] == {"b": {"type": "string"}}
    assert node["required"] == ["b"]
    assert node["description"] == "a node"
    assert node["title"] == "Node"
    assert node["contentMediaType"] == "application/json"
    assert "$ref" not in node


def test_ref_with_schema_metadata_is_still_expanded():
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": {
            "T": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
            }
        },
        "$ref": "#/$defs/T",
    }

    result = ensure_strict_json_schema(schema)

    assert result["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert result["type"] == "object"
    assert result["properties"] == {"value": {"type": "string"}}
    assert result["required"] == ["value"]
    assert result["additionalProperties"] is False
    assert "$ref" not in result


def test_root_ref_with_id_is_still_expanded():
    schema = {
        "$id": "https://example.test/root",
        "$defs": {
            "T": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
            }
        },
        "$ref": "#/$defs/T",
    }

    result = ensure_strict_json_schema(schema)

    assert result["$id"] == "https://example.test/root"
    assert result["type"] == "object"
    assert result["properties"] == {"value": {"type": "string"}}
    assert result["required"] == ["value"]
    assert result["additionalProperties"] is False
    assert "$ref" not in result


def test_nested_ref_with_id_is_rejected_before_resolution():
    schema = {
        "$defs": {"T": {"type": "string"}},
        "type": "object",
        "properties": {
            "value": {
                "$id": "https://example.test/nested",
                "$defs": {"T": {"type": "integer"}},
                "$ref": "#/$defs/T",
            }
        },
    }

    with pytest.raises(UserError, match=r"nested `\$id` resource"):
        ensure_strict_json_schema(schema)


def test_ref_with_anchor_is_still_expanded():
    schema = {
        "$defs": {"T": {"type": "string"}},
        "type": "object",
        "properties": {
            "value": {
                "$anchor": "value",
                "$ref": "#/$defs/T",
            }
        },
    }

    result = ensure_strict_json_schema(schema)

    assert result["properties"]["value"] == {
        "$anchor": "value",
        "type": "string",
    }


def _tree_tool(schema: dict[str, object]) -> FunctionTool:
    async def store_tree(ctx: object, args: str) -> None:
        pass

    return FunctionTool(
        name="store_tree",
        description="Store a tree",
        params_json_schema=schema,
        on_invoke_tool=store_tree,
    )


@pytest.mark.parametrize(
    "item",
    [
        {"$ref": "#", "description": "child"},
        {"allOf": [{"$ref": "#"}], "description": "child"},
    ],
    ids=["direct", "singleton-allOf"],
)
def test_function_tool_preserves_annotated_root_ref(item: dict[str, object]) -> None:
    from jsonschema import Draft202012Validator

    schema = {"type": "object", "properties": {"children": {"type": "array", "items": item}}}
    original = copy.deepcopy(schema)
    result = _tree_tool(schema).params_json_schema

    assert schema == original
    assert result["properties"]["children"]["items"] == {
        "description": "child",
        "anyOf": [{"$ref": "#"}],
    }
    assert ensure_strict_json_schema(copy.deepcopy(result)) == result
    validator = Draft202012Validator(result)
    validator.validate({"children": [{"children": []}]})
    assert not validator.is_valid({"children": [{}]})
    assert not validator.is_valid({"children": [{"children": [], "extra": True}]})
    with pytest.raises(UserError, match="reference whose target was not validated"):
        ensure_strict_json_schema(original, _reject_open_objects=True)


@pytest.mark.parametrize("defs_key", ["$defs", "definitions"])
def test_single_all_of_preserves_recursive_definition(defs_key: str) -> None:
    from jsonschema import Draft202012Validator

    ref = f"#/{defs_key}/Node"
    item = {"allOf": [{"$ref": ref}], "description": "child"}
    node = {"type": "object", "properties": {"children": {"type": "array", "items": item}}}
    schema = {defs_key: {"Node": node}, "type": "object", "properties": {"root": {"$ref": ref}}}
    original = copy.deepcopy(schema)

    result = _tree_tool(schema).params_json_schema
    assert schema == original
    assert result[defs_key]["Node"]["properties"]["children"]["items"] == {
        "description": "child",
        "anyOf": [{"$ref": ref}],
    }
    assert ensure_strict_json_schema(json.loads(json.dumps(result))) == result
    validator = Draft202012Validator(result)
    validator.validate({"root": {"children": [{"children": []}]}})
    assert not validator.is_valid({"root": {"children": [{}]}})
    with pytest.raises(UserError, match="reference whose target was not validated"):
        ensure_strict_json_schema(original, _reject_open_objects=True)


@pytest.mark.parametrize(
    ("target", "expected"), [("Branch", "Branch"), ("Alias", "Branch"), ("Tree", "Tree")]
)
def test_single_all_of_inlines_recursive_definition_independently(
    target: str, expected: str
) -> None:
    from jsonschema import Draft202012Validator

    branch = {"allOf": [{"$ref": "#/$defs/Alias"}], "description": "branch"}
    item = {"allOf": [{"$ref": f"#/$defs/{target}"}]}
    schema = {
        "$defs": {
            "Tree": {"type": "object", "properties": {"branch": branch}},
            "Alias": {"$ref": "#/$defs/Branch"},
            "Branch": {"type": "array", "items": item},
        },
        "type": "object",
        "properties": {"root": {"$ref": "#/$defs/Tree"}},
    }
    result = ensure_strict_json_schema(schema)
    inlined = result["$defs"]["Tree"]["properties"]["branch"]
    assert inlined["description"] == "branch"
    assert inlined["items"] == {"$ref": f"#/$defs/{expected}"}
    assert inlined["items"] is not result["$defs"]["Branch"]["items"]
    validator = Draft202012Validator(json.loads(json.dumps(result)))
    child: object = [] if expected == "Branch" else {"branch": []}
    validator.validate({"root": {"branch": [child]}})
    assert not validator.is_valid({"root": {"branch": [None]}})


def test_bare_recursive_all_of_rejects_pointer_into_removed_entry() -> None:
    node = {"type": "array", "items": {"allOf": [{"$ref": "#/$defs/Node"}]}}
    schema = {
        "$defs": {"Node": node},
        "type": "object",
        "properties": {"root": {"$ref": "#/$defs/Node/items/allOf/0"}},
    }
    with pytest.raises(UserError, match="cannot verify a retained reference"):
        _tree_tool(schema)


def test_missing_retained_ref_reports_strict_conversion_error() -> None:
    schema = {
        "type": "object",
        "properties": {
            "children": {"type": "array", "items": {"allOf": [{"$ref": "#"}]}},
            "missing": {"$ref": "#/$defs/Missing"},
        },
    }
    with pytest.raises(UserError, match="cannot verify a retained reference") as exc:
        _tree_tool(schema)
    assert exc.value.__context__ is None


def test_single_all_of_root_ref_checks_retained_pointers() -> None:
    from jsonschema import Draft202012Validator

    other_item = {"$ref": "#/properties/children/items/allOf/0"}
    schema = {
        "type": "object",
        "properties": {
            "children": {"type": "array", "items": {"allOf": [{"$ref": "#"}]}},
            "others": {"type": "array", "items": other_item},
        },
    }
    tree = {"children": [], "others": [{"children": [], "others": []}]}
    Draft202012Validator(schema).validate(tree)
    with pytest.raises(UserError, match="cannot verify a retained reference"):
        _tree_tool(schema)

    # Flattening removes the allOf entry but preserves the items schema.
    other_item["$ref"] = "#/properties/children/items"
    result = _tree_tool(schema).params_json_schema
    Draft202012Validator(result).validate(tree)


@pytest.mark.parametrize(
    "schema",
    [
        {"$ref": "#"},
        {"$ref": "#", "description": "loop"},
        {"allOf": [{"$ref": "#"}], "description": "loop"},
        {"allOf": [{"allOf": [{"$ref": "#"}]}, {"type": "object"}]},
        {"$defs": {"alias": {"$ref": "#"}}, "$ref": "#/$defs/alias"},
    ],
    ids=["bare", "annotated", "singleton-allOf", "nested-allOf", "alias"],
)
def test_self_only_root_ref_is_rejected(schema: dict[str, object]) -> None:
    with pytest.raises(UserError, match="root"):
        ensure_strict_json_schema(schema)


def test_single_all_of_root_ref_rejects_parent_constraint() -> None:
    child = {"allOf": [{"$ref": "#"}], "minProperties": 2}
    with pytest.raises(UserError, match="incompatible sibling.*minProperties"):
        ensure_strict_json_schema({"type": "object", "properties": {"child": child}})


def test_annotated_recursive_ref_survives_output_and_function_schemas() -> None:
    from typing import Annotated

    from pydantic import BaseModel, Field

    from agents import AgentOutputSchema
    from agents.function_schema import function_schema

    class Step(BaseModel):
        name: str
        next: Annotated["Step", Field(description="next step")] | None = None

    def run_plan(step: Step) -> str:
        return step.name

    output = AgentOutputSchema(Step)
    tool = function_schema(run_plan, strict_json_schema=True)
    for schema in (output.json_schema(), tool.params_json_schema):
        assert schema["type"] == "object"
        step = schema["$defs"]["Step"]
        assert step["additionalProperties"] is False
        assert step["required"] == ["name", "next"]
        assert step["properties"]["next"]["anyOf"] == [
            {"description": "next step", "anyOf": [{"$ref": "#/$defs/Step"}]},
            {"type": "null"},
        ]
        assert ensure_strict_json_schema(copy.deepcopy(schema)) == schema

    value = Step(name="a", next=Step(name="b", next=None))
    assert output.validate_json(value.model_dump_json()) == value
    with pytest.raises(UserError, match="reference whose target was not validated"):
        ensure_strict_json_schema(Step.model_json_schema(), _reject_open_objects=True)


def test_mutually_recursive_annotated_refs_keep_independent_definitions() -> None:
    schema = {
        "definitions": {
            "A/B": {
                "type": "array",
                "items": {"$ref": "#/definitions/Child", "description": "child"},
            },
            "Child": {
                "type": "object",
                "properties": {"parent": {"$ref": "#/definitions/A~1B", "title": "parent"}},
            },
        },
        "type": "object",
        "properties": {"root": {"$ref": "#/definitions/A~1B"}},
    }

    result = ensure_strict_json_schema(schema)
    definitions = result["definitions"]
    child = definitions["A/B"]["items"]
    assert child["description"] == "child"
    assert child["properties"]["parent"] == {
        "title": "parent",
        "anyOf": [{"$ref": "#/definitions/A~1B"}],
    }
    # The use-site description must stay off the shared definition.
    assert "description" not in definitions["Child"]
    assert definitions["Child"]["properties"]["parent"]["title"] == "parent"


def test_recursive_ref_does_not_discard_nested_reference_targets() -> None:
    schema = {
        "$defs": {
            "Node": {
                "type": "object",
                "properties": {
                    "child": {"$ref": "#/$defs/Node", "$defs": {"Name": {"type": "string"}}},
                    "name": {"$ref": "#/$defs/Node/properties/child/$defs/Name"},
                },
            }
        },
        "$ref": "#/$defs/Node",
    }

    with pytest.raises(UserError, match="reference whose target was not validated"):
        ensure_strict_json_schema(copy.deepcopy(schema), _reject_open_objects=True)
    result = ensure_strict_json_schema(schema)
    child = result["$defs"]["Node"]["properties"]["child"]
    assert child["anyOf"] == [{"$ref": "#/$defs/Node"}]
    assert resolve_ref(root=result, ref="#/$defs/Node/properties/child/$defs/Name") == {
        "type": "string"
    }


def test_annotated_recursive_ref_to_enclosing_union() -> None:
    from typing import Annotated

    from pydantic import BaseModel, Field
    from typing_extensions import TypeAliasType

    from agents import AgentOutputSchema

    Tree = TypeAliasType("Tree", str | list[Annotated["Tree", Field(description="branch")]])

    class Forest(BaseModel):
        tree: Tree

    output = AgentOutputSchema(Forest)
    tree = output.json_schema()["$defs"]["Tree"]
    assert tree["anyOf"][1]["items"] == {
        "description": "branch",
        "anyOf": [{"$ref": "#/$defs/Tree"}],
    }
    assert output.validate_json('{"tree":["leaf",["twig"]]}') == Forest(tree=["leaf", ["twig"]])


@pytest.mark.parametrize("singleton", [False, True])
def test_inlined_ref_keeps_other_pointers_to_its_children_strict(singleton: bool) -> None:
    ref = "#/components/schemas/Wrapper"
    schema = {
        "components": {
            "schemas": {
                "Wrapper": {
                    "type": "object",
                    "properties": {
                        "child": {"type": "object", "properties": {"name": {"type": "string"}}}
                    },
                }
            }
        },
        "type": "object",
        "properties": {
            "wrapper": {"allOf": [{"$ref": ref}]}
            if singleton
            else {"$ref": ref, "description": "wrapper"},
            "child": {"$ref": ref + "/properties/child"},
        },
    }

    result = json.loads(json.dumps(ensure_strict_json_schema(schema)))
    child = resolve_ref(root=result, ref=result["properties"]["child"]["$ref"])
    assert child == {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
        "additionalProperties": False,
    }


@pytest.mark.parametrize("alias", [False, True])
def test_recursive_ref_rejects_target_outside_normalized_schema(alias: bool) -> None:
    ref = "#/components/Alias" if alias else "#/components/Node"
    schema = {
        "components": {
            "Alias": {"$ref": "#/components/Node"},
            "Node": {
                "type": "object",
                "properties": {
                    "next": {"anyOf": [{"$ref": ref, "description": "next"}, {"type": "null"}]}
                },
            },
        },
        "type": "object",
        "properties": {"head": {"$ref": ref, "title": "head"}},
    }

    with pytest.raises(UserError, match="cannot verify"):
        ensure_strict_json_schema(schema)


def test_recursive_annotated_alias_keeps_its_reference() -> None:
    from typing import Annotated

    from pydantic import BaseModel, Field
    from typing_extensions import TypeAliasType

    from agents import AgentOutputSchema

    Alias = TypeAliasType("Alias", Annotated["Node", Field(title="alias")])

    class Node(BaseModel):
        next: Annotated[Alias, Field(description="next")] | None

    class Doc(BaseModel):
        head: Alias

    Node.model_rebuild()
    output = AgentOutputSchema(Doc)
    assert output.validate_json('{"head":{"next":null}}') == Doc(head=Node(next=None))
    alias = output.json_schema()["$defs"]["Alias"]
    assert alias["title"] == "alias"
    assert alias["properties"]["next"]["anyOf"][0] == {
        "description": "next",
        "anyOf": [{"$ref": "#/$defs/Alias"}],
    }


def test_acyclic_inlining_preserves_pointer_into_original_all_of() -> None:
    from jsonschema import Draft202012Validator

    ref = "#/components/schemas/Wrapper"
    schema = {
        "components": {"schemas": {"Wrapper": {"allOf": [{"type": "string"}]}}},
        "type": "object",
        "properties": {
            "wrapper": {"$ref": ref, "description": "wrapper"},
            "child": {"$ref": ref + "/allOf/0"},
        },
    }

    result = json.loads(json.dumps(ensure_strict_json_schema(schema)))
    Draft202012Validator(result).validate({"wrapper": "a", "child": "b"})


def test_annotated_alias_cycle_without_a_concrete_target_is_rejected() -> None:
    schema = {
        "components": {"A": {"$ref": "#/components/B"}, "B": {"$ref": "#/components/A"}},
        "type": "object",
        "properties": {"item": {"$ref": "#/components/A", "description": "item"}},
    }
    with pytest.raises(UserError, match="too deeply nested"):
        ensure_strict_json_schema(schema)


def test_reference_to_enclosing_path_outside_the_walk_still_inlines() -> None:
    schema = {
        "components": {
            "Root": {
                "type": "string",
                "contentSchema": {"$ref": "#/components/Root"},
            }
        },
        "type": "object",
        "properties": {"item": {"$ref": "#/components/Root/contentSchema", "description": "item"}},
    }
    result = ensure_strict_json_schema(schema, _reject_open_objects=True)
    assert result["properties"]["item"]["type"] == "string"
    assert result["properties"]["item"]["description"] == "item"


@pytest.mark.parametrize("keyword", ["allOf", "oneOf"])
def test_recursive_conversion_rejects_pointer_into_rewritten_union(keyword: str) -> None:
    from jsonschema import Draft202012Validator

    ref = "#/$defs/Node"
    node = {
        "type": "object",
        "properties": {"next": {"anyOf": [{"$ref": ref, "description": "next"}, {"type": "null"}]}},
        # Flattening the outer allOf can leave the same path naming a different schema.
        "allOf": [{"description": "first"}, {"description": "second"}],
    }
    schema = {
        "$defs": {"Node": {keyword: [node]}},
        "type": "object",
        "properties": {"head": {"$ref": ref}, "child": {"$ref": f"{ref}/{keyword}/0"}},
    }
    instance = {"head": {"next": None}, "child": 1}
    assert not Draft202012Validator(schema).is_valid(instance)
    with pytest.raises(UserError, match="cannot verify"):
        ensure_strict_json_schema(schema)


def test_annotated_recursive_schema_fits_the_copy_depth(monkeypatch: pytest.MonkeyPatch) -> None:
    ref = "#/$defs/Tree"
    schema = {
        "$defs": {"Tree": {"type": "array", "items": {"$ref": ref, "description": "branch"}}},
        "type": "object",
        "properties": {"tree": {"$ref": ref}},
    }

    # The input is four containers deep. The output adds an anyOf list and a reference object.
    monkeypatch.setattr("agents.strict_schema._MAX_SCHEMA_DEPTH", 6)
    result = ensure_strict_json_schema(copy.deepcopy(schema))
    assert ensure_strict_json_schema(copy.deepcopy(result)) == result

    monkeypatch.setattr("agents.strict_schema._MAX_SCHEMA_DEPTH", 5)
    with pytest.raises(UserError, match="too deeply nested"):
        ensure_strict_json_schema(copy.deepcopy(schema))
