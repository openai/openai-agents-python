"""Exercise the effective executor selection through a real embedded thread."""

import asyncio
import json

import pytest

from agents import Agent, RunConfig, Runner, WebSearchTool, function_tool

from .test_codex_children import catalog as catalog
from .test_codex_mutable_tool_hooks import (
    codex_fixture,
    final_message,
    model_endpoint as model_endpoint,
    session_ids as session_ids,
)


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("editor", [False, True])
async def test_executor_selection_keeps_python_functions(
    tmp_path, monkeypatch, model_endpoint, catalog, local, editor
):
    port, requests, items = model_endpoint
    extra = [
        "features.code_mode=false",
        "features.request_permissions_tool=true",
        "tools.update_plan.enabled=true",
        "features.token_budget=true",
    ]
    if editor:
        # Expose tools directly so the local control exercises the catalog's edit handler.
        path = tmp_path / "catalog.json"
        models = json.loads(path.read_text())
        for model in models["models"]:
            model["tool_mode"] = "direct"
        path.write_text(json.dumps(models))
        extra.extend(catalog)
    provider = codex_fixture(tmp_path, port, monkeypatch, extra=extra)
    if not local:
        (tmp_path / "codex" / "environments.toml").write_text("include_local=false\n")
    effects = []

    @function_tool
    def record(value: str) -> str:
        effects.append(value)
        return "tool-receipt"

    items.extend(
        [
            {
                "type": "function_call",
                "id": "item_record",
                "name": "record",
                "call_id": "call_record",
                "arguments": json.dumps({"value": "once"}),
            },
            final_message(),
        ]
    )
    try:
        result = await asyncio.wait_for(
            Runner.run(
                Agent(
                    name="Test",
                    model="v1" if editor else "fixture",
                    tools=[record] if editor else [record, WebSearchTool()],
                ),
                "Record once.",
                run_config=RunConfig(model_provider=provider, tracing_disabled=True),
            ),
            45,
        )
        assert result.final_output == "done" and effects == ["once"] and len(requests) == 2
        names = {
            member.get("name") or member.get("type")
            for spec in requests[0]["tools"]
            for member in spec.get("tools", [spec])
        }
        assert {
            "record",
            "request_user_input",
            "request_permissions",
            "update_plan",
            "new_context",
            "get_context_remaining",
        } <= names
        if not editor:
            assert "web_search" in names
        assert ("apply_patch" in names) == (local and editor)
        workspace = {
            "exec_command",
            "write_stdin",
            "shell",
            "shell_command",
            "apply_patch",
            "view_image",
        }
        assert bool(names & workspace) == local
        assert any(
            i.get("call_id") == "call_record" and "tool-receipt" in str(i.get("output"))
            for i in requests[1]["input"]
        )
    finally:
        await provider.aclose()
