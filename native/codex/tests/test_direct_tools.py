"""Exercise the native public wire boundary using the existing offline scripted provider."""

import asyncio
import json
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from textwrap import dedent

import pytest

from openai_agents import Agent
from openai_agents.codex import (
    ConversationState,
    InMemorySessionStorage,
    LocalEnvironment,
    RunError,
    Session,
    SQLiteSessionStorage,
    WebSearchTool,
    function_tool,
)


def declarations(request):
    """Include incremental catalogs so hidden extra tools cannot evade assertions."""
    catalogs = list(request.get("tools", []))
    for item in request["input"]:
        if item.get("type") in ("additional_tools", "tool_search_output"):
            catalogs.extend(item["tools"])
    return [
        tool
        for declaration in catalogs
        for tool in (declaration["tools"] if declaration["type"] == "namespace" else [declaration])
    ]


def current_direct_declarations(request):
    """Read the current direct catalog, separately from historical discoveries."""
    catalogs = list(request.get("tools", []))
    for item in request["input"]:
        if item.get("type") == "additional_tools":
            catalogs.extend(item["tools"])
            break
    return [
        tool
        for declaration in catalogs
        for tool in (declaration["tools"] if declaration["type"] == "namespace" else [declaration])
    ]


def saved_discoveries(state):
    return [
        row["payload"]
        for row in state["items"]
        if row.get("type") == "response_item"
        and row.get("payload", {}).get("type") == "tool_search_output"
    ]


def inventory(request):
    return {
        tool["name"] if tool["type"] in ("function", "custom") else tool["type"]
        for tool in declarations(request)
    }


@pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-5.4"])
@pytest.mark.parametrize("local", [False, True])
def test_direct_default_exposes_only_the_registered_forecast(mock_model, workspace, model, local):
    calls = []

    @function_tool
    def get_forecast(city: str) -> str:
        """Get a forecast for a city."""
        calls.append(city)
        return "Sunny"

    mock_model.call("get_forecast", {"city": "Paris"})
    mock_model.reply("Sunny")
    result = asyncio.run(
        Agent(model=model, tools=[get_forecast]).run(
            "Forecast?",
            environment=LocalEnvironment(workspace_directory=workspace) if local else None,
        )
    )
    assert result.final_output == "Sunny"
    assert calls == ["Paris"]
    assert all(inventory(request) == {"get_forecast"} for request in mock_model.requests)


def test_direct_mode_without_tools_has_no_implicit_actions(mock_model, workspace):
    mock_model.reply("Done")
    result = asyncio.run(
        Agent(model="gpt-6.2-sol").run(
            "Answer", environment=LocalEnvironment(workspace_directory=workspace)
        )
    )
    assert inventory(mock_model.requests[0]) == set()
    assert result.state["sdk_settings"]["agent"]["tool_mode"] == "direct"


def test_model_steps_reject_a_script_opt_in_before_scheduling_inference():
    from openai_agents.experimental.model_steps import use_model_steps

    async def generate(_request):
        pytest.fail("An unsupported local script request must not schedule inference")

    with use_model_steps(generate), pytest.raises(RunError, match="tool_mode=codex") as error:
        asyncio.run(Agent(model="gpt-6.2-sol", tool_mode="codex").run("Script"))
    assert error.value.code == "invalid_step"


@pytest.mark.parametrize("name", ["exec", "wait"])
def test_direct_python_functions_can_use_script_tool_names(mock_model, name):
    executed = []

    @function_tool(name_override=name)
    def application_function(value: int) -> str:
        executed.append(value)
        return "direct"

    mock_model.call(name, {"value": 7})
    mock_model.reply("Done")
    result = asyncio.run(Agent(model="gpt-6.2-sol", tools=[application_function]).run("Call it"))
    assert result.final_output == "Done"
    assert executed == [7]
    for request in mock_model.requests:
        assert inventory(request) == {name}
        functions = declarations(request)
        assert functions
        for function in functions:
            assert function["type"] == "function"
            assert function["name"] == name
            assert function["parameters"]["properties"]["value"]["type"] == "integer"


@pytest.mark.parametrize("name", ["exec", "lookup"])
def test_custom_payload_cannot_reach_a_direct_python_function(mock_model, name):
    mock_model.respond(
        {
            "type": "custom_tool_call",
            "name": name,
            "call_id": "not-a-python-call",
            "input": 'text("script-" + "host-ran")',
        }
    )
    # The unguarded pinned handler panics before Python dispatch and can ignore cancellation.
    # Use normal SDK cancellation first, with a process deadline to bound that regression.
    script = dedent(
        """
        import asyncio
        import sys
        from openai_agents import Agent
        from openai_agents.codex import RunError, function_tool

        executed = []

        @function_tool(name_override=sys.argv[1])
        def application_function(value: int) -> str:
            executed.append(value)
            return "direct"

        async def run():
            agent = Agent(model="gpt-6.2-sol", tools=[application_function])
            async with agent.session() as session:
                turn = asyncio.create_task(session.run("Try a custom payload"))
                done, _ = await asyncio.wait({turn}, timeout=10)
                if not done:
                    await session.cancel()
                    try:
                        await turn
                    except RunError:
                        pass
                    raise AssertionError("The payload guard did not settle the turn")
                try:
                    await turn
                except RunError as error:
                    assert "Python function tools require function_call payloads" in str(error)
                else:
                    raise AssertionError("An incompatible payload was accepted")
            assert executed == []

        asyncio.run(run())
        """
    )
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, name],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert len(mock_model.requests) == 1
    assert inventory(mock_model.requests[0]) == {name}


@pytest.mark.parametrize("name", ["exec", "wait", "exec_command", "write_stdin", "spawn_agent"])
def test_undeclared_model_actions_cannot_fall_back_to_scripts_or_shell(mock_model, workspace, name):
    executed = []

    @function_tool
    def lookup() -> str:
        executed.append("lookup")
        return "found"

    if name == "exec":
        mock_model.respond(
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "denied",
                "input": "text(await tools.lookup({}))",
            }
        )
    else:
        arguments = {
            "wait": {"cell_id": "unapproved", "yield_time_ms": 1},
            "exec_command": {"cmd": "printf forbidden > forbidden"},
            "write_stdin": {"session_id": 1, "chars": "forbidden\n"},
            "spawn_agent": {"task_name": "unapproved", "message": "Act"},
        }[name]
        mock_model.call(name, arguments, call_id="denied")
    mock_model.reply("Unavailable")
    result = asyncio.run(
        Agent(model="gpt-6.2-sol", tools=[lookup]).run(
            "Try an unavailable action",
            environment=LocalEnvironment(workspace_directory=workspace),
        )
    )
    assert result.final_output == "Unavailable"
    assert executed == []
    assert not (workspace / "forbidden").exists()
    assert len(mock_model.requests) == 2
    assert all(inventory(request) == {"lookup"} for request in mock_model.requests)


def test_deferred_search_remains_direct_and_loads_only_registered_tools(mock_model):
    calls = []

    @function_tool(defer_loading=True)
    def get_forecast(city: str) -> str:
        """Find the forecast by town."""
        calls.append(city)
        return "Sunny"

    mock_model.respond(
        {
            "type": "tool_search_call",
            "call_id": "discover",
            "execution": "client",
            "arguments": {"query": "get_forecast"},
        }
    )
    mock_model.call("get_forecast", {"city": "Paris"})
    mock_model.reply("Sunny")
    result = asyncio.run(Agent(model="gpt-6.2-sol", tools=[get_forecast]).run("Forecast?"))
    assert result.final_output == "Sunny"
    assert calls == ["Paris"]
    assert inventory(mock_model.requests[0]) == {"tool_search"}
    assert "Find the forecast by town" not in json.dumps(mock_model.requests[0])
    assert "get_forecast" in inventory(mock_model.requests[1])
    assert all(
        inventory(request) <= {"tool_search", "get_forecast"} for request in mock_model.requests
    )


def test_deferred_tools_fail_before_inference_without_catalog_search_support(mock_model):
    @function_tool(defer_loading=True)
    def lookup() -> str:
        return "found"

    with pytest.raises(RunError, match="direct deferred functions require a model"):
        asyncio.run(Agent(model="unknown-model-without-search", tools=[lookup]).run("Find it"))
    assert mock_model.requests == []


def test_eager_declaration_keeps_direct_calls_without_catalog_search_support(mock_model):
    calls = []

    @function_tool(defer_loading=False)
    def lookup() -> str:
        calls.append("lookup")
        return "found"

    mock_model.call("lookup", {})
    mock_model.reply("found")
    result = asyncio.run(Agent(model="unknown-model-without-search", tools=[lookup]).run("Find it"))
    assert result.final_output == "found"
    assert calls == ["lookup"]
    assert all(inventory(request) == {"lookup"} for request in mock_model.requests)


def test_explicit_web_search_survives_direct_mode(mock_model):
    mock_model.reply("Done")
    asyncio.run(Agent(model="gpt-5.4", tools=[WebSearchTool()]).run("Search"))
    assert inventory(mock_model.requests[0]) == {"web_search"}


@pytest.mark.parametrize("local_scripts", [False, True])
def test_lite_rejects_explicit_hosted_search_before_inference(mock_model, local_scripts):
    with pytest.raises(RunError, match="hosted web_search is unsupported on Responses Lite"):
        asyncio.run(
            Agent(
                model="gpt-6.2-sol",
                tools=[WebSearchTool()],
                tool_mode="codex" if local_scripts else "direct",
            ).run("Search")
        )
    assert mock_model.requests == []


@pytest.mark.parametrize("local_scripts", [False, True])
def test_a_script_or_direct_call_cannot_bypass_function_approval(mock_model, local_scripts):
    executed = []

    @function_tool(needs_approval=True)
    def write_report() -> str:
        executed.append("write")
        return "written"

    if local_scripts:
        mock_model.respond(
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "script",
                "input": "text(await tools.write_report({}))",
            }
        )
    else:
        mock_model.call("write_report", {})
    mock_model.reply("Denied")
    result = asyncio.run(
        Agent(
            model="gpt-6.2-sol",
            tools=[write_report],
            tool_mode="codex" if local_scripts else "direct",
            approval_handler=lambda request: False,
        ).run("Write")
    )
    assert result.final_output == "Denied"
    assert executed == []
    assert "Rejected by application" in json.dumps(mock_model.requests[1]["input"])
    permitted = {"write_report", "exec", "wait"} if local_scripts else {"write_report"}
    assert all(inventory(request) <= permitted for request in mock_model.requests)


def test_script_opt_in_and_direct_sessions_keep_independent_preferences(mock_model):
    executed = []

    @function_tool
    def lookup() -> str:
        executed.append("lookup")
        return "found"

    direct = Agent(model="gpt-6.2-sol", tools=[lookup])
    scripts = replace(direct, tool_mode="codex")
    mock_model.respond(
        {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": "script",
            "input": "text(await tools.lookup({}))",
        }
    )
    mock_model.reply("Script done")
    mock_model.call("lookup", {})
    mock_model.reply("Direct done")

    async def run():
        async with scripts.session() as scripted, direct.session() as ordinary:
            assert (await scripted.run("Script")).final_output == "Script done"
            assert (await ordinary.run("Direct")).final_output == "Direct done"

    asyncio.run(run())
    assert executed == ["lookup", "lookup"]
    assert "exec" in inventory(mock_model.requests[0])
    assert inventory(mock_model.requests[2]) == {"lookup"}
    assert direct.tool_mode == "direct" and scripts.tool_mode == "codex"


def test_local_script_opt_in_does_not_implicitly_grant_workspace_shell(mock_model, workspace):
    @function_tool
    def lookup() -> str:
        return "found"

    mock_model.respond(
        {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": "script",
            "input": """
                const forbidden = ["exec_command", "write_stdin", "apply_patch", "view_image"];
                const unexpected = ALL_TOOLS.filter(t => forbidden.includes(t.name));
                text("unexpected=" + JSON.stringify(unexpected));
                try {
                    await tools.exec_command({cmd: "printf forbidden > forbidden"});
                } catch {
                    text("blocked-shell");
                }
                text(await tools.lookup({}));
            """,
        }
    )
    mock_model.reply("Done")
    asyncio.run(
        Agent(model="gpt-6.2-sol", tools=[lookup], tool_mode="codex").run(
            "Look up", environment=LocalEnvironment(workspace_directory=workspace)
        )
    )
    assert not (workspace / "forbidden").exists()
    output = next(
        item["output"]
        for item in mock_model.requests[1]["input"]
        if item["type"] == "custom_tool_call_output"
    )
    for text in ("unexpected=[]", "blocked-shell", "found"):
        assert text in str(output)
    assert all(inventory(request) <= {"lookup", "exec", "wait"} for request in mock_model.requests)


def test_resume_uses_current_preference_and_never_restores_a_script_grant(mock_model):
    for _ in range(3):
        mock_model.reply("Done")

    async def run():
        storage = InMemorySessionStorage()
        scripted = Agent(model="gpt-6.2-sol", tool_mode="codex")
        first = await scripted.run("Start", storage=storage, environment=None)
        assert first.state["sdk_settings"]["agent"]["tool_mode"] == "codex"
        with pytest.raises(RunError, match="tool_mode"):
            async with Session.resume(first.session_id, storage=storage):
                pytest.fail("Saved settings cannot opt into local execution")
        direct = Agent(model="gpt-6.2-sol")
        second = await direct.run(
            "Resume directly", session_id=first.session_id, storage=storage, environment=None
        )
        assert second.session_id == first.session_id
        assert second.state["sdk_settings"]["agent"]["tool_mode"] == "direct"
        async with Session.resume(second.session_id, storage=storage) as session:
            await session.run("Keep direct mode")

    asyncio.run(run())
    assert "exec" in inventory(mock_model.requests[0])
    assert inventory(mock_model.requests[1]) == inventory(mock_model.requests[2]) == set()


@pytest.mark.parametrize("stored", [False, True], ids=["raw", "sqlite"])
@pytest.mark.parametrize("initial_scripts", [False, True], ids=["from-direct", "from-scripts"])
@pytest.mark.parametrize("current_scripts", [False, True], ids=["to-direct", "to-scripts"])
def test_cold_resume_preserves_history_with_current_explicit_grants(
    mock_model, tmp_path, stored, initial_scripts, current_scripts
):
    calls = []

    def request_lookup(scripts, call_id):
        if scripts:
            mock_model.respond(
                {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "call_id": call_id,
                    "input": "text(await tools.lookup({}))",
                }
            )
        else:
            mock_model.call("lookup", {}, call_id=call_id)

    request_lookup(initial_scripts, "first-call")
    mock_model.reply("first-answer")
    # Saved script history must not grant exec to a caller that now selects direct calls.
    if not current_scripts:
        mock_model.respond(
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "ungranted-script",
                "input": "text(await tools.lookup({}))",
            }
        )
    request_lookup(current_scripts, "second-call")
    mock_model.reply("second-answer")

    # A separate worker must exit before resume; no live engine or Python callback can survive.
    script = dedent(
        """
        import asyncio
        import sys
        from openai_agents import Agent
        from openai_agents.codex import SQLiteSessionStorage, function_tool

        calls = []

        @function_tool
        def lookup() -> str:
            calls.append("first")
            return "first-tool-output"

        async def run():
            first = await Agent(
                model="gpt-6.2-sol",
                tools=[lookup],
                tool_mode="codex" if sys.argv[1] == "True" else "direct",
            ).run(
                "Start",
                storage=SQLiteSessionStorage(sys.argv[3]) if sys.argv[2] == "True" else None,
                environment=None,
            )
            assert first.final_output == "first-answer"
            assert calls == ["first"]
            print(first.state.to_json())

        asyncio.run(run())
        """
    )
    path = tmp_path / "sessions.db"
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, str(initial_scripts), str(stored), str(path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    checkpoint = ConversationState.from_json(completed.stdout)
    assert checkpoint["sdk_settings"]["agent"]["tool_mode"] == (
        "codex" if initial_scripts else "direct"
    )

    async def run():
        @function_tool(name_override="lookup")
        def current_lookup() -> str:
            calls.append("second")
            return "second-tool-output"

        # Bind only this worker's explicit tools and preference to the retained conversation.
        current = Agent(
            model="gpt-6.2-sol",
            tools=[current_lookup],
            tool_mode="codex" if current_scripts else "direct",
        )
        options = (
            {"storage": SQLiteSessionStorage(path), "session_id": checkpoint.session_id}
            if stored
            else {"state": checkpoint}
        )
        async with current.session(environment=None, **options) as resumed:
            assert resumed.snapshot()["sdk_settings"]["agent"]["tool_mode"] == (
                "codex" if current_scripts else "direct"
            )
            second = await resumed.run("Continue")
        assert second.final_output == "second-answer"
        assert second.session_id == checkpoint.session_id
        assert second.state["sdk_settings"]["agent"]["tool_mode"] == (
            "codex" if current_scripts else "direct"
        )

    asyncio.run(run())
    assert calls == ["second"]
    resumed_requests = mock_model.requests[2:]
    permitted = {"lookup", "exec", "wait"} if current_scripts else {"lookup"}
    assert resumed_requests
    assert all(inventory(request) <= permitted for request in resumed_requests)
    assert "first-tool-output" in json.dumps(resumed_requests[0]["input"])
    assert "first-answer" in json.dumps(resumed_requests[0]["input"])
    assert "second-tool-output" in json.dumps(resumed_requests[-1]["input"])


@pytest.mark.parametrize("stored", [False, True], ids=["raw", "sqlite"])
def test_restored_scripts_do_not_override_a_current_direct_function_named_exec(
    mock_model, tmp_path, stored
):
    calls = []

    @function_tool(name_override="exec")
    def application_exec(value: int) -> str:
        calls.append(value)
        return f"application-{value}"

    mock_model.respond(
        {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": "historical-script",
            "input": 'text("historical-script-output")',
        }
    )
    mock_model.reply("first-answer")
    for value in (1, 2):
        mock_model.call("exec", {"value": value})
        mock_model.reply(f"application-{value}")

    async def run():
        path = tmp_path / "sessions.db"
        first = await Agent(model="gpt-6.2-sol", tool_mode="codex").run(
            "Start", storage=SQLiteSessionStorage(path) if stored else None, environment=None
        )
        original = first.state.to_json()
        current = Agent(model="gpt-6.2-sol", tools=[application_exec])
        options = (
            {"storage": SQLiteSessionStorage(path), "session_id": first.session_id}
            if stored
            else {"state": ConversationState.from_json(original)}
        )
        second = await current.run("Call the application function", environment=None, **options)
        assert second.final_output == "application-1"
        assert first.state.to_json() == original
        third = await current.run(
            "Call it again",
            state=ConversationState.from_json(second.state.to_json()),
            environment=None,
        )
        assert third.final_output == "application-2"
        assert third.session_id == first.session_id

    asyncio.run(run())
    assert calls == [1, 2]
    assert "historical-script-output" in json.dumps(mock_model.requests[2]["input"])
    for request in mock_model.requests[2:]:
        assert inventory(request) == {"exec"}
        for declaration in declarations(request):
            assert declaration["type"] == "function"
            assert declaration["parameters"]["properties"]["value"]["type"] == "integer"


def test_resume_replaces_discovered_catalogs_with_current_direct_schema(mock_model):
    calls = []

    @function_tool(defer_loading=True)
    def lookup(city: str) -> str:
        calls.append(city)
        return "first-tool-output"

    mock_model.respond(
        {
            "type": "tool_search_call",
            "call_id": "discover",
            "execution": "client",
            "arguments": {"query": "lookup"},
        }
    )
    mock_model.call("lookup", {"city": "Paris"})
    mock_model.reply("first-answer")
    mock_model.call("lookup", {"city": 7})
    mock_model.reply("second-answer")

    async def run():
        first = await Agent(model="gpt-6.2-sol", tools=[lookup]).run("Find it")

        historical = saved_discoveries(first.state)
        assert historical

        @function_tool(name_override="lookup", defer_loading=False)
        def current_lookup(city: int) -> str:
            calls.append(city)
            return "second-tool-output"

        second = await Agent(model="gpt-6.2-sol", tools=[current_lookup]).run(
            "Continue", state=ConversationState.from_json(first.state.to_json())
        )
        assert second.final_output == "second-answer"
        assert saved_discoveries(second.state)[: len(historical)] == historical

    asyncio.run(run())
    assert calls == ["Paris", 7]
    for request in mock_model.requests[3:]:
        assert inventory(request) == {"lookup"}
        for declaration in current_direct_declarations(request):
            assert declaration["parameters"]["properties"]["city"]["type"] == "integer"
    assert "first-tool-output" in json.dumps(mock_model.requests[3]["input"])
    assert any(item["type"] == "tool_search_output" for item in mock_model.requests[3]["input"])


@pytest.mark.parametrize("stored", [False, True], ids=["raw", "sqlite"])
def test_repeat_direct_restore_renews_matching_and_changed_tool_schemas(
    mock_model, tmp_path, stored
):
    calls = []

    @function_tool
    def lookup(value: int) -> str:
        calls.append(value)
        return f"old-tool-{value}"

    @function_tool(name_override="lookup")
    def current_lookup(value: str) -> str:
        calls.append(value)
        return f"current-tool-{value}"

    for value in (1, "two", "three"):
        mock_model.call("lookup", {"value": value})
        mock_model.reply(f"answer-{value}")

    async def run():
        path = tmp_path / "sessions.db"
        result = await Agent(model="gpt-6.2-sol", tools=[lookup]).run(
            "Start", storage=SQLiteSessionStorage(path) if stored else None, environment=None
        )
        first_id = result.session_id
        for value in ("two", "three"):
            checkpoint = result.state.to_json()
            options = (
                {"storage": SQLiteSessionStorage(path), "session_id": first_id}
                if stored
                else {"state": ConversationState.from_json(checkpoint)}
            )
            result = await Agent(model="gpt-6.2-sol", tools=[current_lookup]).run(
                f"Continue with {value}", environment=None, **options
            )
            assert result.final_output == f"answer-{value}"
            assert result.session_id == first_id

    asyncio.run(run())
    assert calls == [1, "two", "three"]
    for index, request in enumerate(mock_model.requests):
        assert inventory(request) == {"lookup"}
        expected = "integer" if index < 2 else "string"
        for declaration in declarations(request):
            assert declaration["parameters"]["properties"]["value"]["type"] == expected
    assert "old-tool-1" in json.dumps(mock_model.requests[4]["input"])
    assert "current-tool-two" in json.dumps(mock_model.requests[4]["input"])


@pytest.mark.parametrize("stored", [False, True], ids=["raw", "sqlite"])
def test_repeat_script_restore_renews_the_current_script_catalog(mock_model, tmp_path, stored):
    calls = []

    @function_tool
    def lookup(value: int) -> str:
        calls.append(value)
        return f"tool-{value}"

    for value in (1, 2, 3):
        mock_model.respond(
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": f"script-{value}",
                "input": f'text(await tools.lookup({{"value": {value}}}))',
            }
        )
        mock_model.reply(f"answer-{value}")

    async def run():
        path = tmp_path / "sessions.db"
        result = None
        for value in (1, 2, 3):
            options = {}
            if stored:
                options["storage"] = SQLiteSessionStorage(path)
                if result is not None:
                    options["session_id"] = result.session_id
            elif result is not None:
                options["state"] = ConversationState.from_json(result.state.to_json())
            result = await Agent(model="gpt-6.2-sol", tools=[lookup], tool_mode="codex").run(
                f"Look up {value}", environment=None, **options
            )
            assert result.final_output == f"answer-{value}"

    asyncio.run(run())
    assert calls == [1, 2, 3]
    for request in mock_model.requests:
        assert "exec" in inventory(request)
        assert inventory(request) <= {"lookup", "exec", "wait"}
    assert "tool-1" in json.dumps(mock_model.requests[4]["input"])
    assert "tool-2" in json.dumps(mock_model.requests[4]["input"])


def test_repeat_deferred_restore_preserves_discovery_with_current_grants(mock_model):
    calls = []

    @function_tool(defer_loading=True)
    def lookup(value: int) -> str:
        calls.append(value)
        return f"tool-{value}"

    for value in (1, 2, 3):
        mock_model.respond(
            {
                "type": "tool_search_call",
                "call_id": f"discover-{value}",
                "execution": "client",
                "arguments": {"query": "lookup"},
            }
        )
        mock_model.call("lookup", {"value": value})
        mock_model.reply(f"answer-{value}")

    async def run():
        state = None
        historical = []
        for value in (1, 2, 3):
            result = await Agent(model="gpt-6.2-sol", tools=[lookup]).run(
                f"Find {value}", state=state, environment=None
            )
            assert result.final_output == f"answer-{value}"
            current = saved_discoveries(result.state)
            assert current[: len(historical)] == historical
            historical = current
            state = ConversationState.from_json(result.state.to_json())

    asyncio.run(run())
    assert calls == [1, 2, 3]
    for index, request in enumerate(mock_model.requests):
        assert inventory(request) <= {"lookup", "tool_search"}
        if index % 3 == 0:
            assert {
                tool.get("name", tool["type"]) for tool in current_direct_declarations(request)
            } == {"tool_search"}
        else:
            assert "lookup" in inventory(request)
    assert "tool-1" in json.dumps(mock_model.requests[6]["input"])
    assert "tool-2" in json.dumps(mock_model.requests[6]["input"])


def test_direct_agent_tools_keep_child_grants_after_parent_resume(mock_model):
    calls = []

    @function_tool
    def lookup() -> str:
        calls.append("lookup")
        return "found"

    for _ in range(2):
        mock_model.call("specialist", {"input": "Find it"})
        mock_model.respond(
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "forbidden-script",
                "input": "text(await tools.lookup({}))",
            }
        )
        mock_model.call("lookup", {})
        mock_model.reply("found")
        mock_model.reply("Done")

    child = Agent(model="gpt-6.2-sol", tools=[lookup])
    parent = Agent(model="gpt-6.2-sol", tools=[child.as_tool("specialist", "Find evidence")])

    async def run():
        storage = InMemorySessionStorage()
        first = await parent.run("Ask", storage=storage, environment=None)
        assert first.final_output == "Done"
        async with parent.session(
            session_id=first.session_id, storage=storage, environment=None
        ) as resumed:
            assert (await resumed.run("Ask again")).final_output == "Done"

    asyncio.run(asyncio.wait_for(run(), timeout=30))
    assert calls == ["lookup", "lookup"]
    assert len(mock_model.requests) == 10
    for start in (0, 5):
        for index in (start, start + 4):
            assert inventory(mock_model.requests[index]) == {"specialist"}
        for index in (start + 1, start + 2, start + 3):
            assert inventory(mock_model.requests[index]) == {"lookup"}


@pytest.mark.parametrize("local_scripts", [False, True])
def test_native_children_require_explicit_current_complete_grants(
    mock_model, workspace, local_scripts
):
    @function_tool
    def lookup() -> str:
        pytest.fail("A rejected child grant must not dispatch application tools")

    with pytest.raises(RunError, match="Native children require"):
        asyncio.run(
            Agent(
                model="gpt-6.2-sol",
                subagents=True,
                tool_mode="codex" if local_scripts else "direct",
                tools=[lookup],
            ).run("Delegate", environment=LocalEnvironment(workspace_directory=workspace))
        )
    assert mock_model.requests == []


def test_retained_child_state_is_rejected_before_restore_or_inference(mock_model):
    mock_model.reply("Done")

    async def run():
        agent = Agent(model="gpt-6.2-sol")
        first = await agent.run("Start")
        state = ConversationState.from_json(first.state.to_json())
        # Even an untrusted child entry must be rejected before restoring its history.
        state["children"] = [dict(first.state)]
        with pytest.raises(RunError, match="Native children require"):
            await agent.run("Restore", state=state)

    asyncio.run(run())
    assert len(mock_model.requests) == 1
    assert inventory(mock_model.requests[0]) == set()


@pytest.mark.parametrize("catalog", ["scripts", "discovered"])
@pytest.mark.parametrize("stored", [False, True], ids=["raw", "sqlite"])
def test_restore_preserves_catalog_evidence_and_calls_without_replaying(
    mock_model, tmp_path, catalog, stored
):
    calls = []

    def previous(value: int) -> str:
        calls.append(value)
        return f"previous-{value}"

    def current(value: str) -> str:
        calls.append(value)
        return f"current-{value}"

    previous_tool = function_tool(
        previous, name_override="lookup", defer_loading=catalog == "discovered"
    )
    current_tool = function_tool(current, name_override="lookup")
    if catalog == "scripts":
        mock_model.respond(
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "original-script",
                "input": 'text(await tools.lookup({"value": 1}))',
            }
        )
    else:
        mock_model.respond(
            {
                "type": "tool_search_call",
                "call_id": "original-discovery",
                "execution": "client",
                "arguments": {"query": "lookup"},
            }
        )
        mock_model.call("lookup", {"value": 1})
    mock_model.reply("Before")
    for value in ("two", "three"):
        mock_model.call("lookup", {"value": value})
        mock_model.reply(f"After {value}")

    async def run():
        path = tmp_path / "catalog.db"
        first = Agent(
            model="gpt-6.2-sol",
            tools=[previous_tool],
            tool_mode="codex" if catalog == "scripts" else "direct",
        )
        result = await first.run(
            "Start", environment=None, storage=SQLiteSessionStorage(path) if stored else None
        )
        session_id = result.session_id
        for value in ("two", "three"):
            original = result.state.to_json()
            retained = [
                (index, deepcopy(row))
                for index, row in enumerate(result.state["items"])
                if row.get("type") == "world_state"
                or (
                    row.get("type") == "response_item"
                    and row.get("payload", {}).get("type")
                    in (
                        "additional_tools",
                        "tool_search_output",
                        "tool_search_call",
                        "function_call",
                        "function_call_output",
                        "custom_tool_call",
                        "custom_tool_call_output",
                    )
                )
            ]
            assert any(
                row.get("payload", {}).get("type") in ("additional_tools", "tool_search_output")
                for _, row in retained
            )
            options = (
                {"storage": SQLiteSessionStorage(path), "session_id": session_id}
                if stored
                else {"state": ConversationState.from_json(original)}
            )
            previous_state = result.state
            result = await Agent(model="gpt-6.2-sol", tools=[current_tool]).run(
                "Continue", environment=None, **options
            )
            assert result.final_output == f"After {value}"
            assert previous_state.to_json() == original
            for index, row in retained:
                assert result.state["items"][index] == row

    asyncio.run(run())
    assert calls == [1, "two", "three"]
    start = 2 if catalog == "scripts" else 3
    for request in mock_model.requests[start:]:
        assert inventory(request) == {"lookup"}
        for declaration in declarations(request):
            assert declaration["parameters"]["properties"]["value"]["type"] == "string"
