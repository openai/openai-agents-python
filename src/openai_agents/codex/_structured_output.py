"""Use the same strict schema for the provider and local answer validation."""

import json
from collections.abc import Callable
from copy import deepcopy
from typing import Any, TypeAlias

OutputType: TypeAlias = type[Any] | dict[str, Any]


class StructuredOutput:
    """One turn's schema, parser and validated value."""

    def __init__(self, declaration: OutputType):
        from openai_agents.classic.agent_output import AgentOutputSchema
        from openai_agents.classic.strict_schema import ensure_strict_json_schema
        from openai_agents.codex.extensions.json_output import json_schema_check

        self._parse: Callable[[str], Any]
        if isinstance(declaration, dict):
            self.schema = ensure_strict_json_schema(deepcopy(declaration))
            if self.schema.get("type") != "object":
                raise ValueError("output_type requires a JSON Schema with an object root")
            self._parse = json.loads
        else:
            output = AgentOutputSchema(declaration)
            self.schema = output.json_schema()
            self._parse = output.validate_json
        self.matches = json_schema_check(self.schema)
        self.value: Any = None

    def parse(self, text: str) -> bool:
        # A custom Python validator runs on the same bounded worker pool as a guardrail.
        self.value = self._parse(text)
        return True
