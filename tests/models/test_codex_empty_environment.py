"""Exercise the effective executor selection through a real embedded thread."""

import asyncio
import json

import pytest

from agents import Agent, RunConfig, Runner, WebSearchTool, function_tool

from .test_codex_children import catalog as catalog
from .test_codex_live_runtime import call, open_session as open_session, provider as provider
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


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    ("local", "model", "subagents", "expected"),
    [
        (True, "direct", None, True),
        (False, "direct", None, True),
        (True, "direct", False, False),
        (False, "direct", True, True),
        (True, "fixture", None, False),
    ],
)
async def test_private_collaboration_follows_selected_model(
    tmp_path, model_endpoint, open_session, local, model, subagents, expected
):
    _, requests, items = model_endpoint
    items.append(final_message())
    environment = {"workspace": str(tmp_path)} if local else None
    async with open_session(
        Agent(name="Test", model=model), environment=environment, subagents=subagents
    ) as session:
        result = await asyncio.wait_for(session.run("Answer briefly."), 30)
        assert result.final_output == "done"
    names = {
        member.get("name") for spec in requests[0]["tools"] for member in spec.get("tools", [spec])
    }
    assert "request_user_input" not in names
    assert ("spawn_agent" in names) == expected


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("subagents", [None, True])
async def test_private_child_inherits_current_function_but_no_workspace(
    tmp_path, model_endpoint, open_session, subagents
):
    _, requests, steps = model_endpoint
    parent = [
        dict(
            call(
                "spawn_agent",
                "spawn",
                message="Record once.",
                task_name="record",
                fork_turns="none",
            ),
            namespace="collaboration",
        ),
        dict(call("wait_agent", "wait"), namespace="collaboration"),
        final_message(),
    ]
    child = [
        call("record", "deny", value="denied"),
        call("record", "allow", value="once"),
        call("exec_command", "write", cmd="touch child-write"),
        final_message(),
    ]

    def choose(request):
        nested = request.get("client_metadata", {}).get("x-openai-subagent")
        return (child if nested else parent).pop(0)

    steps.extend([choose] * (len(parent) + len(child)))
    effects = []

    decisions = []

    async def approve(request):
        decisions.append((request.kind, request.call_id))
        return request.call_id == "allow"

    @function_tool(needs_approval=True)
    def record(value: str) -> str:
        effects.append(value)
        return "recorded"

    async with open_session(
        Agent(name="Test", model="direct", tools=[record]),
        environment=None,
        subagents=subagents,
        approval_handler=approve,
    ) as session:
        result = await asyncio.wait_for(session.run("Delegate."), 30)
    assert result.final_output == "done"
    assert not parent and not child
    assert decisions == [("function_tool", "deny"), ("function_tool", "allow")]
    assert effects == ["once"]
    assert not (tmp_path / "child-write").exists()
    for request in requests:
        names = {
            member.get("name") for spec in request["tools"] for member in spec.get("tools", [spec])
        }
        assert "record" in names
        assert not names & {
            "exec_command",
            "write_stdin",
            "apply_patch",
            "view_image",
            "request_permissions",
        }


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    ("previous", "model", "subagents", "expected"),
    [
        (None, "direct", None, True),
        (False, "direct", None, True),
        (True, "direct", False, False),
        (True, "fixture", None, False),
    ],
)
async def test_private_restore_uses_current_collaboration(
    model_endpoint, open_session, previous, model, subagents, expected
):
    _, requests, steps = model_endpoint
    effects = []

    def binding(label):
        @function_tool
        def record() -> str:
            effects.append(label)
            return "recorded"

        return record

    steps.append(final_message())
    original = Agent(name="Test", model="direct", tools=[binding("original")])
    async with open_session(original, environment=None, subagents=previous) as session:
        saved = (await session.run("Start.")).state

    parent = [
        dict(
            call("spawn_agent", "spawn", message="Record.", task_name="record", fork_turns="none"),
            namespace="collaboration",
        ),
    ]
    if expected:
        parent.append(dict(call("wait_agent", "wait"), namespace="collaboration"))
    parent.append(final_message())
    child = [call("record", "record"), final_message()] if expected else []

    def choose(request):
        nested = request.get("client_metadata", {}).get("x-openai-subagent")
        return (child if nested else parent).pop(0)

    steps.extend([choose] * (len(parent) + len(child)))
    current = Agent(name="Test", model=model, tools=[binding("current")])
    async with open_session(
        current, environment=None, subagents=subagents, state=json.loads(saved.to_json())
    ) as resumed:
        result = await asyncio.wait_for(resumed.run("Delegate."), 30)
    names = {
        member.get("name") for spec in requests[1]["tools"] for member in spec.get("tools", [spec])
    }
    assert ("spawn_agent" in names) == expected
    assert result.final_output == "done" and not parent and not child
    assert effects == (["current"] if expected else [])
    assert result.state["items"][: len(saved["items"])] == saved["items"]
