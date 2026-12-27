"""The output schemas repeat the shape the prompts show, and nothing more (#169).

The prompt text and the schema both describe the answer. If they drift, the model
is told one thing and constrained to another, so each schema is compared with the
JSON example in its own prompt.
"""

import json
import re

import pytest

from pipeline import prompts
from pipeline.grouper import build_grouping_request, build_outcome_request
from pipeline.summarizer import build_summary_request
from smoke_summary_request import MEETING, THREAD

# prompt text, schema constant, and the properties the prompt says may be null.
KINDS = {
    "grouping": (prompts.GROUPING_INSTRUCTIONS, prompts.GROUPING_OUTPUT_CONFIG,
                 {"legislationName"}),
    "summary": (prompts.SUMMARY_INSTRUCTIONS, prompts.SUMMARY_OUTPUT_CONFIG, set()),
    "outcome": (prompts.OUTCOME_PROMPT, prompts.OUTCOME_OUTPUT_CONFIG,
                {"result", "resolution"}),
}

STRUCTURE_KEYWORDS = {
    "object": {"type", "properties", "required", "additionalProperties"},
    "array": {"type", "items"},
    "string": {"type"},
    "integer": {"type"},
}


def _example(prompt: str) -> dict:
    block = re.search(r"```json\n(.*?)```", prompt, re.DOTALL).group(1)
    # OUTCOME_PROMPT is a .format template, and lists alternatives with または.
    block = block.replace("{{", "{").replace("}}", "}")
    return json.loads(re.sub(r" または [^,\n]+", "", block))


def _schema(config: dict) -> dict:
    assert set(config) == {"format"}
    assert set(config["format"]) == {"type", "schema"}
    assert config["format"]["type"] == "json_schema"
    return config["format"]["schema"]


def _assert_same_shape(schema, example, nullable, name="answer"):
    kind = schema["type"]
    if name in nullable:
        assert kind == ["string", "null"], name
        kind = "string"
        assert set(schema) == {"type"}, name
    else:
        assert set(schema) == STRUCTURE_KEYWORDS[kind], (
            f"{name}: rules about content belong in the prompt text")
    if kind == "object":
        # Order too: Sonnet 5 writes properties in the schema's order.
        assert list(schema["properties"]) == list(example), name
        assert schema["required"] == list(example), name
        assert schema["additionalProperties"] is False, name
        for key, child in schema["properties"].items():
            _assert_same_shape(child, example[key], nullable, key)
    elif kind == "array":
        _assert_same_shape(schema["items"], example[0], nullable, f"{name}[]")
    else:
        assert type(example) is {"string": str, "integer": int}[kind], name


@pytest.mark.parametrize("kind", KINDS)
def test_schema_has_the_shape_its_prompt_shows(kind):
    prompt, config, nullable = KINDS[kind]
    _assert_same_shape(_schema(config), _example(prompt), nullable)


def test_each_builder_sends_its_own_schema():
    """The three constants are interchangeable to every other check."""
    model = "claude-x"
    sent = {
        "grouping": build_grouping_request(MEETING, "g", model),
        "summary": build_summary_request(MEETING, THREAD, MEETING["speeches"], "s", model),
        "outcome": build_outcome_request(MEETING, "o", model),
    }
    for kind, request in sent.items():
        assert request["params"]["output_config"] is KINDS[kind][1], kind
