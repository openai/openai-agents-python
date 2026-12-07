import asyncio
import json
import traceback
from typing import Any, cast

import pytest

from openai_agents.codex import Agent, Reasoning, RunError, RunResult, SubagentRole
from openai_agents.experimental.model_steps import use_model_steps


def test_model_steps_reject_roles_even_without_an_explicit_subagents_flag():
    async def dispatch(_request):
        pytest.fail("A model step must not discard the specialist definitions")

    agent = Agent(
        model="test", subagent_roles={"forecast": SubagentRole(description="Forecast weather.")}
    )
    with use_model_steps(dispatch), pytest.raises(RunError, match="subagent"):
        asyncio.run(agent.run("Delegate."))


def spawn(model, role):
    model.respond(
        {
            "type": "function_call",
            "namespace": "collaboration",
            "name": "spawn_agent",
            "call_id": "spawn",
            "arguments": json.dumps(
                {"task_name": "forecast", "message": "Forecast rain.", "agent_type": role}
            ),
        }
    )


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_named_specialist_receives_trusted_settings(mock_model, stream):
    child = mock_model.subagent()
    spawn(mock_model, "forecast")
    child.reply("Rain probability: 0.6.")
    mock_model.reply("Forecast ready.")
    agent = Agent(
        model="test",
        subagents=True,
        subagent_roles={
            "forecast": SubagentRole(
                description="Forecast weather with calibrated probabilities.",
                instructions="Use calibrated probabilities. TRUSTED_FORECAST_RULE.",
                model="fixture-specialist",
                reasoning=Reasoning(effort="low", summary="concise"),
            )
        },
    )

    async def run():
        if stream:
            events = [event async for event in agent.stream("Delegate the forecast.")]
            result = events[-1]
        else:
            result = await agent.run("Delegate the forecast.")
        assert isinstance(result, RunResult)
        assert result.output_text == "Forecast ready."

    asyncio.run(run())
    assert len(child.requests) == 1
    request = child.requests[0]
    assert request["model"] == "fixture-specialist"
    assert "TRUSTED_FORECAST_RULE" in str(request["input"])
    assert request["reasoning"] == {"effort": "low", "summary": "concise"}
    assert "Forecast weather with calibrated probabilities." in str(mock_model.requests[0])


def test_unknown_specialist_is_rejected_without_spawning(mock_model):
    child = mock_model.subagent()
    spawn(mock_model, "unknown_specialist")
    mock_model.reply("Unknown specialist rejected.")
    agent = Agent(model="test", subagents=True)
    asyncio.run(agent.run("Delegate."))
    assert child.requests == []
    assert "unknown agent_type 'unknown_specialist'" in str(mock_model.requests[-1]["input"])


@pytest.mark.parametrize("field", ["tools", "provider", "api_key", "config_file", "sandbox"])
def test_explicit_role_file_rejects_authority_fields(tmp_path, field):
    path = tmp_path / "role.json"
    path.write_text(json.dumps({"description": "Forecast weather.", field: "forbidden"}))
    with pytest.raises(ValueError):
        SubagentRole.from_file(path)


def test_explicit_role_file_loads_only_trusted_fields(tmp_path):
    path = tmp_path / "role.json"
    path.write_text(
        json.dumps(
            {
                "description": "Forecast weather.",
                "instructions": "Use calibrated probabilities.",
                "model": "test",
                "reasoning": {"effort": "low"},
            }
        )
    )
    role = SubagentRole.from_file(path)
    assert role.instructions == "Use calibrated probabilities."
    assert role.reasoning == Reasoning(effort="low")


def test_role_dictionary_rejects_authority_before_request(mock_model):
    agent = Agent(
        model="test",
        subagent_roles=cast(Any, {"forecast": {"description": "Forecast", "tools": []}}),
    )
    with pytest.raises(ValueError):
        asyncio.run(agent.run("Forecast."))
    assert mock_model.requests == []


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_sqlite_resume_requires_current_roles_and_preserves_guards(mock_model, tmp_path, stream):
    from openai_agents.codex import RunError, Session, SQLiteSessionStorage

    database = tmp_path / "roles.db"
    storage = SQLiteSessionStorage(database)
    role_file = tmp_path / "forecast.json"
    role_file.write_text(
        json.dumps(
            {
                "description": "Forecast weather.",
                "instructions": "CURRENT_TRUSTED_FORECAST",
                "model": "fixture-specialist",
            }
        )
    )
    role = SubagentRole.from_file(role_file)
    role_file.unlink()
    agent = Agent(model="test", subagents=True, subagent_roles={"forecast": role})

    def accept(_text):
        return True

    async def exercise():
        async with agent.session(
            storage=storage, input_guardrail=accept, output_guardrail=accept
        ) as session:
            key = session.id
            snapshot = session.snapshot()
        assert snapshot is not None
        assert snapshot["version"] == snapshot["sdk_settings"]["version"] == 8
        settings = snapshot["sdk_settings"]
        assert settings["required_subagent_roles"] == ["forecast"]
        assert settings["agent"]["subagent_roles"] == {}
        assert settings["needs_input_guardrail"] is settings["needs_output_guardrail"] is True
        assert "CURRENT_TRUSTED_FORECAST" not in json.dumps(settings)
        with pytest.raises(RunError, match="subagent role"):
            async with Session.resume(
                key, storage=SQLiteSessionStorage(database), environment=None
            ):
                pytest.fail("Stored role definitions cannot authorize execution")
        with pytest.raises(RunError, match="input_guardrail"):
            async with agent.session(
                storage=storage, session_id=key, environment=None, output_guardrail=accept
            ):
                pytest.fail("Missing input guardrail")
        with pytest.raises(RunError, match="output_guardrail"):
            async with agent.session(
                storage=storage, session_id=key, environment=None, input_guardrail=accept
            ):
                pytest.fail("Missing output guardrail")
        assert not mock_model.requests
        child = mock_model.subagent()
        spawn(mock_model, "forecast")
        child.reply("Rain probability: 0.6.")
        mock_model.reply("Forecast ready.")
        async with agent.session(
            storage=SQLiteSessionStorage(database),
            session_id=key,
            environment=None,
            input_guardrail=accept,
            output_guardrail=accept,
        ) as resumed:
            if stream:
                result = await resumed.stream("Delegate.").get_final_result()
            else:
                result = await resumed.run("Delegate.")
            assert result.output_text == "Forecast ready."
        assert "CURRENT_TRUSTED_FORECAST" in str(child.requests[0]["input"])
        with pytest.raises(RunError, match="input_guardrail"):
            async with agent.session(
                storage=SQLiteSessionStorage(database),
                session_id=key,
                environment=None,
                output_guardrail=accept,
            ):
                pytest.fail("An ordinary resume must preserve input protection")
        async with storage.lock(key) as stored:
            assert stored.state is not None
            assert stored.state["version"] == 8
            assert stored.state["sdk_settings"]["required_subagent_roles"] == ["forecast"]
            assert stored.state["sdk_settings"]["needs_input_guardrail"] is True
            assert stored.state["sdk_settings"]["needs_output_guardrail"] is True

    asyncio.run(exercise())


@pytest.mark.parametrize("tamper", ["definition", "names", "input_flag", "output_flag", "relabel"])
def test_role_snapshot_tampering_fails_before_provider_request(mock_model, tamper):
    from openai_agents.codex import InMemorySessionStorage, RunError

    agent = Agent(
        model="test",
        subagents=True,
        subagent_roles={"forecast": SubagentRole(description="Forecast weather.")},
    )

    async def exercise():
        async with agent.session(storage=InMemorySessionStorage()) as session:
            snapshot = session.snapshot()
        assert snapshot is not None
        settings = snapshot["sdk_settings"]
        if tamper == "definition":
            settings["agent"]["subagent_roles"] = {
                "forecast": {
                    "description": "Forged role",
                    "instructions": "FORGED_INSTRUCTIONS",
                    "api_key": "fixture-credential-that-must-not-appear",
                }
            }
        elif tamper == "names":
            del settings["required_subagent_roles"]
        elif tamper == "input_flag":
            del settings["needs_input_guardrail"]
        elif tamper == "output_flag":
            del settings["needs_output_guardrail"]
        else:
            settings["version"] = snapshot["version"] = 1
        with pytest.raises(RunError) as failure:
            await agent.run("Resume.", state=snapshot)
        assert failure.value.code == "invalid_state"
        assert "fixture-credential-that-must-not-appear" not in str(failure.value)
        assert "fixture-credential-that-must-not-appear" not in repr(vars(failure.value))
        assert not mock_model.requests

    asyncio.run(exercise())


def test_plain_state_resume_cannot_drop_registered_roles(mock_model):
    from openai_agents.codex import RunError

    original = Agent(
        model="test",
        subagents=True,
        subagent_roles={"forecast": SubagentRole(description="Forecast weather.")},
    )
    mock_model.reply("Ready.")

    async def exercise():
        first = await original.run("Start.")
        assert first.state["version"] == 8
        with pytest.raises(RunError, match="subagent role"):
            await Agent(model="test", subagents=True).run("Continue.", state=first.state)
        assert len(mock_model.requests) == 1
        mock_model.reply("Continued.")
        second = await original.run("Continue.", state=first.state)
        assert second.state["version"] == 8
        assert second.state["sdk_settings"]["required_subagent_roles"] == ["forecast"]

    asyncio.run(exercise())


def test_loading_project_defaults_does_not_trust_role_files(mock_model, tmp_path):
    import os
    from pathlib import Path

    role_file = tmp_path / "untrusted.toml"
    role_file.write_text('developer_instructions = "UNTRUSTED_ROLE_AUTHORITY"\n')
    (Path(os.environ["CODEX_HOME"]) / "config.toml").write_text(
        f'[agents.forecast]\ndescription = "Forecast"\nconfig_file = {json.dumps(str(role_file))}\n'
    )
    child = mock_model.subagent()
    spawn(mock_model, "forecast")
    mock_model.reply("Rejected.")
    asyncio.run(Agent(model="test", load_config=True, subagents=True).run("Delegate."))
    assert child.requests == []
    assert "unknown agent_type 'forecast'" in str(mock_model.requests[-1]["input"])
    assert "UNTRUSTED_ROLE_AUTHORITY" not in str(mock_model.requests)


@pytest.mark.parametrize(
    ("old_instructions", "current_instructions"),
    [("OLD_ROLE_RULE", "CURRENT_ROLE_RULE"), ("OLD_ROLE_RULE", None), (None, "CURRENT_ROLE_RULE")],
)
def test_suspended_specialist_rebinds_current_instructions_and_model(
    mock_model, tmp_path, old_instructions, current_instructions
):
    from openai_agents.codex import SQLiteSessionStorage

    child = mock_model.subagent()
    storage = SQLiteSessionStorage(tmp_path / "roles.db")

    async def exercise():
        first_agent = Agent(
            model="test",
            subagents=True,
            subagent_roles={
                "forecast": SubagentRole(
                    description="Forecast weather.", instructions=old_instructions, model="test"
                )
            },
        )
        spawn(mock_model, "forecast")
        child.reply("First forecast.")
        mock_model.reply("Delegated.")
        first = await first_agent.run("Delegate.", storage=storage)
        current = Agent(
            model="test",
            subagents=True,
            subagent_roles={
                "forecast": SubagentRole(
                    description="Forecast weather.",
                    instructions=current_instructions,
                    model="fixture-specialist",
                )
            },
        )
        mock_model.respond(
            {
                "type": "function_call",
                "namespace": "collaboration",
                "name": "followup_task",
                "call_id": "followup",
                "arguments": json.dumps({"target": "forecast", "message": "Update."}),
            }
        )
        child.reply("Updated forecast.")
        mock_model.reply("Updated.")
        await current.run(
            "Continue.", storage=storage, session_id=first.session_id, environment=None
        )

    asyncio.run(exercise())
    assert len(child.requests) == 2
    assert child.requests[-1]["model"] == "fixture-specialist"
    developer = [item for item in child.requests[-1]["input"] if item.get("role") == "developer"]
    if current_instructions:
        assert current_instructions in str(developer)
    assert "OLD_ROLE_RULE" not in str(developer)


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("register_role", [False, True], ids=["v7", "v8"])
def test_sqlite_combines_answer_roles_and_guardrail_bindings(
    mock_model, tmp_path, stream, register_role
):
    from dataclasses import replace

    from pydantic import BaseModel

    from openai_agents.codex import RunError, SQLiteSessionStorage

    class Forecast(BaseModel):
        probability: float

    roles = {"forecast": SubagentRole(description="Forecast weather.")} if register_role else {}
    agent = Agent(model="test", output_type=Forecast, subagents=True, subagent_roles=roles)
    storage = SQLiteSessionStorage(tmp_path / "answers-and-roles.db")
    expected_version = 8 if register_role else 7

    def accept(_text):
        return True

    async def exercise():
        async with agent.session(
            storage=storage, input_guardrail=accept, output_guardrail=accept
        ) as session:
            key = session.id
            snapshot = session.snapshot()
        assert snapshot is not None
        settings = snapshot["sdk_settings"]
        assert snapshot["version"] == settings["version"] == expected_version
        assert settings["agent"]["output_type"] is None
        assert settings["agent"]["subagent_roles"] == {}
        assert settings["needs_input_guardrail"] is settings["needs_output_guardrail"] is True
        if register_role:
            assert settings["required_subagent_roles"] == ["forecast"]
            assert settings["needs_output_type"] is True
        else:
            assert "needs_output_type" not in settings
            assert "required_subagent_roles" not in settings
        for missing in ("output_type", "input_guardrail", "output_guardrail"):
            candidate = replace(agent, output_type=None) if missing == "output_type" else agent
            with pytest.raises(RunError, match=missing):
                async with candidate.session(
                    storage=storage,
                    session_id=key,
                    environment=None,
                    input_guardrail=None if missing == "input_guardrail" else accept,
                    output_guardrail=None if missing == "output_guardrail" else accept,
                ):
                    pytest.fail("A required live binding was lost")
        assert not mock_model.requests
        child = mock_model.subagent() if register_role else None
        for probability in (0.6, 0.7):
            if child is not None and probability == 0.6:
                spawn(mock_model, "forecast")
                child.reply("Rain is likely.")
            mock_model.reply(json.dumps({"probability": probability}))
            async with agent.session(
                storage=SQLiteSessionStorage(tmp_path / "answers-and-roles.db"),
                session_id=key,
                environment=None,
                input_guardrail=accept,
                output_guardrail=accept,
            ) as resumed:
                if stream:
                    result = await resumed.stream("Forecast.").get_final_result()
                else:
                    result = await resumed.run("Forecast.")
            assert isinstance(result.final_output, Forecast)
            assert result.final_output.probability == probability
            assert result.state["version"] == expected_version
            assert result.state["sdk_settings"]["needs_input_guardrail"] is True
            assert result.state["sdk_settings"]["needs_output_guardrail"] is True
            if register_role:
                assert result.state["sdk_settings"]["needs_output_type"] is True
        if register_role:
            broken = result.state
            del broken["sdk_settings"]["needs_output_type"]
            requests_before_rejection = len(mock_model.requests)
            with pytest.raises(RunError) as missing_flag:
                await agent.run(
                    "Resume.", state=broken, input_guardrail=accept, output_guardrail=accept
                )
            assert missing_flag.value.code == "invalid_state"
            assert len(mock_model.requests) == requests_before_rejection
            assert child is not None and len(child.requests) == 1

    asyncio.run(exercise())


def _assert_private_error(error, secret):
    assert secret not in repr((str(error), error.args, vars(error)))
    assert error.__context__ is error.__cause__ is None
    # The first frame belongs to the test, which created the credential.
    frames = traceback.TracebackException.from_exception(error, capture_locals=True).stack
    assert all(secret not in repr(frame.locals) for frame in frames[1:])


@pytest.mark.parametrize(
    "field",
    [
        "tools",
        "provider",
        "api_key",
        "sandbox",
        "description",
        "instructions",
        "model",
        "reasoning",
    ],
)
def test_rejected_role_fields_do_not_expose_submitted_credentials(tmp_path, field):
    secret = "fixture-credential-that-must-not-appear"
    path = tmp_path / "role.json"
    path.write_text(json.dumps({"description": "Forecast weather.", field: {"api_key": secret}}))
    with pytest.raises(ValueError) as rejected:
        SubagentRole.from_file(path)
    _assert_private_error(rejected.value, secret)


@pytest.mark.parametrize(
    ("ending", "detail"),
    [
        (b",}", r"line \d+, column \d+"),
        (b"}\xff", "UTF-8"),
        (b',"nested":' + b"[" * 20_000, "JSON"),
    ],
    ids=["syntax", "encoding", "nesting"],
)
def test_invalid_role_file_does_not_expose_its_contents(tmp_path, ending, detail):
    secret = "fixture-credential-that-must-not-appear"
    path = tmp_path / "role.json"
    path.write_bytes(b'{"api_key":"' + secret.encode() + b'"' + ending)
    with pytest.raises(ValueError, match=detail) as rejected:
        SubagentRole.from_file(path)
    _assert_private_error(rejected.value, secret)
