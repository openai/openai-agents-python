import json
from types import MappingProxyType

import pytest
from openai.types.responses.response_output_message_param import ResponseOutputMessageParam
from openai.types.responses.response_output_text_param import ResponseOutputTextParam

from agents.util._json import _to_dump_compatible, json_dumps


@pytest.mark.parametrize(
    "text",
    [
        "\x7f",
        "".join(chr(point) for point in range(0x7F, 0xA0)),
        "\u061c\u200e\u200f",
        "\u2028\u2029\u202a\u202b\u202c\u202d\u202e",
        "\u2066\u2067\u2068\u2069",
        "\ud800\udbff\udc00\udfff",
        "\ud83d\ude00",
        '\x00\b\f\n\r\t\x1f"\\',
    ],
)
def test_json_dumps_preserves_selected_escapes(text: str) -> None:
    value = {text: text}
    rendered = json_dumps(value)
    assert rendered == json.dumps(value)
    assert json.loads(rendered) == json.loads(json.dumps(value))
    rendered.encode("utf-8")


def test_json_dumps_keeps_ordinary_unicode_and_literal_escapes() -> None:
    text = (
        "Москва 東京 😀 می\u200cروم 👩\u200d💻"
        "~\xa0\u061b\u061d\u200b\u2010\u2027\u202f\u2065\u206a\ud7ff\ue000"
        r" \u202e \u007f \ud800 \n \\"
    )
    assert json_dumps({"text": text}) == json.dumps({"text": text}, ensure_ascii=False)


def test_json_dumps_preserves_formatted_lines() -> None:
    rendered = json_dumps({"text": "東京\u2028\u2029\x85\x7f"}, indent=2)
    assert rendered.splitlines() == ["{", '  "text": "東京\\u2028\\u2029\\u0085\\u007f"', "}"]


def test_json_dumps_preserves_interleaved_escapes_in_keys_and_values() -> None:
    text = "東\u2028\ud800👋\x7f\u2028\udfff\\u2028" * 300
    escaped = r"東\u2028\ud800👋\u007f\u2028\udfff\\u2028" * 300
    assert json_dumps({text: text}, indent=2) == f'{{\n  "{escaped}": "{escaped}"\n}}'


def test_json_dumps_escapes_multiple_ranges_after_many_fields() -> None:
    fields = [f"field {i}\u2028" for i in range(600)]
    fields.append("a\x7fb\x9fc\u061cd\u200ee\u2029f\u202eg\u2066h\u2069i\ud800j\udfff")
    assert json_dumps(fields) == json.dumps(fields)


def test_to_dump_compatible():
    # Given a list of message dictionaries, ensure the returned list is a deep copy.
    input_iter = [
        ResponseOutputMessageParam(
            id="a75654dc-7492-4d1c-bce0-89e8312fbdd7",
            content=[
                ResponseOutputTextParam(
                    type="output_text",
                    text="Hey, what's up?",
                    annotations=[],
                    logprobs=[],
                )
            ].__iter__(),
            role="assistant",
            status="completed",
            type="message",
        )
    ].__iter__()
    # this fails if any of the properties are Iterable objects.
    # result = json.dumps(input_iter)
    result = json.dumps(_to_dump_compatible(input_iter))
    assert (
        result
        == """[{"id": "a75654dc-7492-4d1c-bce0-89e8312fbdd7", "content": [{"type": "output_text", "text": "Hey, what's up?", "annotations": [], "logprobs": []}], "role": "assistant", "status": "completed", "type": "message"}]"""  # noqa: E501
    )


def test_to_dump_compatible_preserves_non_dict_mapping_values():
    # A non-dict Mapping (e.g. MappingProxyType) must be preserved as an object,
    # recursing into its values, instead of collapsing to a list of its keys.
    out = _to_dump_compatible({"config": MappingProxyType({"timeout": 30, "retries": 3})})
    assert out == {"config": {"timeout": 30, "retries": 3}}
    # A top-level mapping is preserved as an object, not flattened to its keys.
    assert _to_dump_compatible(MappingProxyType({"a": 1, "b": 2})) == {"a": 1, "b": 2}
