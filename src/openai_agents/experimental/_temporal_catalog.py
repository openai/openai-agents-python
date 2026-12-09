"""Workflow-owned tool dispatch with read-only catalog queries in a remote activity."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

from openai_agents.classic import FunctionTool
from openai_agents.codex.errors import EngineError, RunError
from openai_agents.codex.extensions.json_output import json_schema_check
from openai_agents.codex.tool import Tool

from ._catalog import select_names
from .model_steps import _Invoke, _StepTool, _tool

_RESERVED = {"browse_catalog", "invoke_tool", "start_agent", "collect_agent"}
_MAX_SOURCE_BYTES = 64 * 1024
_MAX_RESULT_BYTES = 256 * 1024


@dataclass(frozen=True)
class _Entry:
    definition: dict[str, Any]
    invoke: _Invoke


@dataclass(frozen=True)
class _View:
    entries: dict[str, _Entry]
    digest: str


def _build_view(revision: str, view: str, tools: Sequence[FunctionTool]) -> _View:
    entries: dict[str, _Entry] = {}
    for tool in tools:
        if type(tool) is not FunctionTool:
            raise ValueError("Catalog entries must be plain activity_as_tool wrappers")
        spec, invoke = _tool(tool)
        name = spec["name"]
        if (
            not re.fullmatch(r"[a-zA-Z_$][a-zA-Z_$0-9]*", name)
            or name in _RESERVED
            or name in entries
        ):
            raise ValueError("Expected a unique, unreserved JavaScript identifier")
        schema = deepcopy(spec["inputSchema"])
        definition = {"name": name, "description": spec["description"], "parameters": schema}
        entries[name] = _Entry(definition, invoke)
    # Bind recorded replies to the view and revision, even for identical schemas.
    # Preserve declaration order because JavaScript can page through ALL_TOOLS by index.
    encoded = json.dumps(
        [revision, view, [entry.definition for entry in entries.values()]],
        sort_keys=True,
        allow_nan=False,
    )
    return _View(entries, hashlib.sha256(encoded.encode()).hexdigest())


def _schema(*fields: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {field: {"type": "string"} for field in fields},
        "required": list(fields),
        "additionalProperties": False,
    }


class TemporalToolCatalog:
    """Expose approved activities to model-step agents through two ordinary tools.

    Register `catalog.browse` once per worker along with the business activities.
    Supply trusted `activity_as_tool` wrappers only. Choose a view in workflow code.
    A view grants access to every listed tool, even without a preceding browse.
    Keep the same revision on all workers serving that queue. Change the revision
    when the activity bindings change, even if the model-visible schemas stay the same.
    """

    def __init__(self, *, revision: str, views: Mapping[str, Sequence[FunctionTool]]) -> None:
        if not revision.strip() or not views or any(not key.strip() for key in views):
            raise ValueError("Supply a catalog revision and named views")
        self._revision = revision
        self._views = {name: _build_view(revision, name, tools) for name, tools in views.items()}

    @activity.defn(name="codex_browse_catalog")
    async def browse(self, request: dict[str, str]) -> dict[str, str]:
        """Evaluate one read-only query against the exact requested view."""
        view = self._views.get(request["view"])
        if (
            view is None
            or request["revision"] != self._revision
            or request["digest"] != view.digest
        ):
            raise ApplicationError("Catalog view mismatch", non_retryable=True)
        metadata = [
            {"name": name, "description": entry.definition["description"]}
            for name, entry in view.entries.items()
        ]
        try:
            names = await select_names(request["source"], metadata)
        except EngineError:
            # Never include source, tool metadata or script output in activity errors.
            raise ApplicationError("Catalog query failed", non_retryable=True) from None
        result = json.dumps([view.entries[name].definition for name in names], allow_nan=False)
        if len(result) > _MAX_RESULT_BYTES:
            raise ApplicationError("Catalog selection is too large", non_retryable=True)
        return {"digest": view.digest, "result": result}

    def tools(self, *, view: str) -> list[Tool]:
        """Bind a trusted view to browse_catalog and invoke_tool for one workflow."""
        selected = self._views[view]

        async def browse(_call_id: str, args: dict[str, Any]) -> str:
            source = args.get("source")
            if (
                len(args) != 1
                or not isinstance(source, str)
                or not source.strip()
                or len(source.encode()) > _MAX_SOURCE_BYTES
            ):
                raise RunError("Invalid catalog source", code="invalid_step")
            reply = await workflow.execute_activity(
                self.browse,
                {
                    "view": view,
                    "revision": self._revision,
                    "digest": selected.digest,
                    "source": source,
                },
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            # Replay may return a previous worker's recorded result.
            if reply["digest"] != selected.digest:
                raise RunError("Catalog view changed during replay", code="invalid_step")
            return reply["result"]

        async def invoke(call_id: str, args: dict[str, Any]) -> str:
            name, encoded = args.get("name"), args.get("arguments_json")
            entry = selected.entries.get(name) if isinstance(name, str) else None
            if entry is None:
                raise RunError("Tool unavailable in this view", code="invalid_step")
            # Compiling every schema during workflow replay can exhaust the task deadline.
            validate = json_schema_check(entry.definition["parameters"])
            if len(args) != 2 or not isinstance(encoded, str) or not await validate(encoded):
                raise RunError("Invalid catalog tool arguments", code="invalid_step")
            arguments = json.loads(encoded)
            if not isinstance(arguments, dict):
                raise RunError("Expected a tool argument object", code="invalid_step")
            result: str = await entry.invoke(call_id, arguments)
            return result

        return [
            _StepTool(
                name="browse_catalog",
                description=(
                    "Run read-only JavaScript over ALL_TOOLS entries with name and description. "
                    "Make at most one query per response. "
                    "You must call text() once with an array of names. A bare expression "
                    "produces no output. Use invoke_tool with a returned schema. "
                    "For example, to find stock tools, run "
                    "text(ALL_TOOLS.filter(t => t.description.includes('stock')).map(t => t.name))"
                ),
                parameters=_schema("source"),
                invoke=browse,
                is_catalog_browse=True,
            ),
            _StepTool(
                name="invoke_tool",
                description="Call a listed tool by name. Pass its arguments as a JSON string.",
                parameters=_schema("name", "arguments_json"),
                invoke=invoke,
            ),
        ]
