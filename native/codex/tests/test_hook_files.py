import asyncio
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

import openai_agents.codex.engine as engine_module
from openai_agents.codex import Agent, Hook, InMemorySessionStorage, RunError, Session


def write_hooks(path, command, *, event="UserPromptSubmit"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"hooks": {event: [{"hooks": [{"type": "command", "command": command}]}]}})
    )
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_alpha_does_not_discover_hook_files(mock_model, workspace):
    write_hooks(Path(os.environ["CODEX_HOME"]) / "hooks.json", "touch personal")
    write_hooks(workspace / ".codex/hooks.json", "touch project")
    mock_model.reply("Ready.")
    asyncio.run(Agent(model="test", load_config=True).run("Hello.", workspace=workspace))
    assert not (workspace / "personal").exists()
    assert not (workspace / "project").exists()


def test_executor_personal_and_project_files_run_and_stream(mock_model, workspace):
    personal = Path(os.environ["CODEX_HOME"]) / "hooks.json"
    project = workspace / ".codex/hooks.json"
    hooks = Hook.from_file(personal, trusted_sha256=write_hooks(personal, "touch personal"))
    hooks += Hook.from_file(project, trusted_sha256=write_hooks(project, "touch project"))
    mock_model.reply("First.")
    mock_model.reply("Second.")

    async def run():
        agent = Agent(model="test", hooks=hooks)
        await agent.run("Hello.", workspace=workspace)
        assert (workspace / "personal").exists()
        assert (workspace / "project").exists()
        (workspace / "personal").unlink()
        (workspace / "project").unlink()
        async with agent.stream("Again.", workspace=workspace) as stream:
            async for _ in stream:
                pass
        assert (workspace / "personal").exists()
        assert (workspace / "project").exists()

    asyncio.run(run())


def test_executor_changed_file_requires_new_approval_on_resume(mock_model, workspace):
    path = workspace / ".codex/hooks.json"
    hooks = Hook.from_file(path, trusted_sha256=write_hooks(path, "touch approved"))
    storage = InMemorySessionStorage()
    agent = Agent(model="test", hooks=hooks)
    mock_model.reply("First.")
    mock_model.reply("Third.")

    async def run():
        async with agent.session(storage=storage, workspace=workspace) as session:
            await session.run("First.")
            key = session.id
        assert (workspace / "approved").exists()
        (workspace / "approved").unlink()
        digest = write_hooks(path, "touch changed")
        with pytest.raises(RunError, match="hooks"):
            async with Session.resume(key, storage=storage, environment=None):
                pytest.fail("Storage cannot authorize hooks")
        with pytest.raises(RunError, match="hook file"):
            await agent.run("Second.", session_id=key, storage=storage, workspace=workspace)
        assert not (workspace / "approved").exists()
        assert not (workspace / "changed").exists()
        agent.hooks = Hook.from_file(path, trusted_sha256=digest)
        await agent.run("Third.", session_id=key, storage=storage, workspace=workspace)
        assert (workspace / "changed").exists()

    asyncio.run(run())


@pytest.mark.parametrize("deleted", [False, True], ids=["changed", "deleted"])
def test_approved_file_must_match_before_initial_load(tmp_path, deleted):
    path = tmp_path / "hooks.json"
    digest = write_hooks(path, "exit 2", event="PreToolUse")
    if deleted:
        path.unlink()
    else:
        write_hooks(path, "echo replaced", event="PreToolUse")

    with pytest.raises(RunError, match="hook file") as exc:
        Hook.from_file(path, trusted_sha256=digest)
    assert exc.value.code == "session_bindings_required"
    assert Hook.from_file(path, trusted_sha256=None) == []


def test_unapproved_contents_are_rejected_before_parsing(tmp_path):
    path = tmp_path / "hooks.json"
    digest = write_hooks(path, "exit 2")
    path.write_text("not JSON")
    with pytest.raises(RunError, match="hook file"):
        Hook.from_file(path, trusted_sha256=digest)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="Invalid trusted") as error:
        Hook.from_file(path, trusted_sha256=digest)
    assert error.value.__context__ is None


def test_unsupported_command_options_are_rejected(tmp_path):
    path = tmp_path / "hooks.json"
    path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"hooks": [{"type": "command", "command": "exit 2", "async": True}]}
                    ]
                }
            }
        )
    )
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="Only command"):
        Hook.from_file(path, trusted_sha256=digest)


def test_replaced_file_does_not_block_or_follow_symlink(tmp_path):
    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO replacement is a Unix boundary")
    path = tmp_path / "hooks.json"
    digest = write_hooks(path, "exit 2")
    path.unlink()
    os.mkfifo(path)
    with pytest.raises(RunError, match="hook file"):
        Hook.from_file(path, trusted_sha256=digest)
    path.unlink()
    other = tmp_path / "other.json"
    write_hooks(other, "exit 2")
    path.symlink_to(other)
    with pytest.raises(RunError, match="hook file"):
        Hook.from_file(path, trusted_sha256=digest)


@pytest.mark.parametrize("deleted", [False, True], ids=["changed", "deleted"])
@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_stale_file_blocks_open_and_resume_before_executor(mock_model, workspace, deleted, stream):
    path = workspace / ".codex/hooks.json"
    digest = write_hooks(path, "exit 2", event="PreToolUse")
    hooks = Hook.from_file(path, trusted_sha256=digest)
    # A second valid hook must not mask the missing restriction.
    hooks.append(Hook(event="Stop", command="echo done"))
    agent = Agent(model="test", hooks=hooks)
    storage = InMemorySessionStorage()

    async def run():
        async with agent.session(storage=storage, workspace=workspace) as session:
            key = session.id
        if deleted:
            path.unlink()
        else:
            write_hooks(path, "echo changed")

        # Opening the native session is what makes the executor available.
        with patch.object(
            engine_module.Engine,
            "_start_request",
            side_effect=AssertionError("stale policy reached the native engine"),
        ):
            for session_id in (None, key):
                with pytest.raises(RunError, match="hook file") as exc:
                    if stream:
                        async with agent.stream(
                            "Go.", storage=storage, session_id=session_id, workspace=workspace
                        ) as events:
                            await events.get_final_result()
                    else:
                        await agent.run(
                            "Go.", storage=storage, session_id=session_id, workspace=workspace
                        )
                assert exc.value.code == "session_bindings_required"
        digest = write_hooks(path, "echo reviewed")
        agent.hooks = Hook.from_file(path, trusted_sha256=digest)
        async with agent.session(storage=storage, session_id=key, workspace=workspace):
            pass

    asyncio.run(run())
    assert mock_model.requests == []


def test_untrusted_path_is_not_read_and_tokens_are_preserved(tmp_path):
    from openai_agents.codex.hooks import _hook_config

    with patch("openai_agents.codex.hooks._read_hook_file", side_effect=AssertionError("read")):
        assert Hook.from_file(tmp_path / "not-authorized", trusted_sha256=None) == []
    path = tmp_path / "hooks.json"
    command = "echo '$HOME ${CLAUDE_PLUGIN_ROOT}'"
    digest = write_hooks(path, command)
    hooks = Hook.from_file(path, trusted_sha256=digest)
    assert _hook_config(hooks)["UserPromptSubmit"][0]["hooks"][0]["command"] == command
    # Even a replacement after validation can only submit the captured command.
    contents = path.read_bytes()

    def replace_after_read(_source):
        write_hooks(path, "echo unreviewed")
        return contents

    with patch("openai_agents.codex.hooks._read_hook_file", replace_after_read):
        assert _hook_config(hooks)["UserPromptSubmit"][0]["hooks"][0]["command"] == command
    with pytest.raises(RunError, match="hook file"):
        _hook_config(hooks)


@pytest.mark.parametrize(
    "field,value",
    [
        ("async", True),
        ("run_once", True),
        ("conditions", {"tool": "safe"}),
        ("timeout", 0),
        ("timeout", True),
        ("timeout", "10"),
    ],
)
def test_unsupported_handler_conditions_reject_the_whole_file(tmp_path, field, value):
    path = tmp_path / "hooks.json"
    handler = {"type": "command", "command": "echo guarded", field: value}
    path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"hooks": [{"type": "command", "command": "echo earlier"}, handler]}
                    ]
                }
            }
        )
    )
    with pytest.raises(ValueError):
        Hook.from_file(path, trusted_sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def test_duplicate_fields_are_rejected_and_metadata_is_supported(tmp_path):
    path = tmp_path / "hooks.json"
    path.write_text('{"hooks": {}, "hooks": {}}')
    with pytest.raises(ValueError, match="Invalid trusted"):
        Hook.from_file(path, trusted_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    path.write_text('{"description": "Reviewed hooks", "hooks": {}}')
    assert Hook.from_file(path, trusted_sha256=hashlib.sha256(path.read_bytes()).hexdigest()) == []


def test_trusted_command_failure_policy(tmp_path):
    from openai_agents.codex.hooks import _hook_config

    path = tmp_path / "hooks.json"
    handler = {"type": "command", "command": "check", "timeout": 2}

    def load():
        path.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [handler]}]}}))
        return Hook.from_file(path, trusted_sha256=hashlib.sha256(path.read_bytes()).hexdigest())

    default = _hook_config(load())
    assert "onFailure" not in default["PreToolUse"][0]["hooks"][0]
    handler["onFailure"] = "continue"
    assert _hook_config(load()) == default
    handler["onFailure"] = "block"
    hooks = load()
    assert hooks[0].on_failure == "block"
    assert _hook_config(hooks)["PreToolUse"][0]["hooks"] == [handler]
    handler["onFailure"] = "ignore"
    with pytest.raises(ValueError, match="on_failure"):
        load()
    with pytest.raises(RunError, match="hook file"):
        _hook_config(hooks)
