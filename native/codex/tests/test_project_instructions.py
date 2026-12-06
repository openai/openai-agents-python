import asyncio
import hashlib
import os
from pathlib import Path

import pytest

from openai_agents.codex import Agent, LocalEnvironment, RunError
from openai_agents.codex.extensions.project_instructions import (
    ProjectInstructions,
    load_project_instructions,
)


def test_order_receipts_and_explicit_user_file(tmp_path):
    root = tmp_path / "project"
    cwd = root / "nested"
    cwd.mkdir(parents=True)
    user = tmp_path / "user.txt"
    user.write_text("User guidance", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("Outside root", encoding="utf-8")
    (root / "AGENTS.md").write_text("Root guidance", encoding="utf-8")
    (cwd / "AGENTS.md").write_text("Nested guidance", encoding="utf-8")
    result = load_project_instructions(root=root, cwd=cwd, user_file=user)
    assert result.instructions == "User guidance\n\nRoot guidance\n\nNested guidance"
    assert [source.source for source in result.sources] == ["user", "project", "project"]
    assert [source.path for source in result.sources] == [
        user,
        root / "AGENTS.md",
        cwd / "AGENTS.md",
    ]
    assert result.sources[0].sha256 == hashlib.sha256(b"User guidance").hexdigest()
    assert result.sha256 == hashlib.sha256(result.instructions.encode()).hexdigest()
    assert result.root == root and result.cwd == cwd
    assert result.filenames == ("AGENTS.md",)
    assert result.user_file == user
    assert result.allow_imports is False and result.import_files == ()


def test_custom_names_and_exact_total_byte_budget(tmp_path):
    (tmp_path / "GUIDE").write_bytes("é".encode())
    (tmp_path / "RULES").write_bytes(b"123")
    (tmp_path / "AGENTS.md").write_bytes(b"Ignored")
    result = load_project_instructions(
        root=tmp_path, cwd=tmp_path, filenames=("GUIDE", "RULES"), max_bytes=5
    )
    assert result.instructions == "é\n\n123"
    assert result.max_bytes == 5
    assert [source.size_bytes for source in result.sources] == [2, 3]
    with pytest.raises(ValueError, match="byte budget"):
        load_project_instructions(
            root=tmp_path, cwd=tmp_path, filenames=("GUIDE", "RULES"), max_bytes=4
        )


def test_no_user_discovery_and_imports_are_literal_by_default(tmp_path):
    (tmp_path / "AGENTS.md").write_text("@private.txt\n", encoding="utf-8")
    (tmp_path / "private.txt").write_text("Must not load", encoding="utf-8")
    result = load_project_instructions(root=tmp_path, cwd=tmp_path)
    assert result.instructions == "@private.txt\n"
    assert len(result.sources) == 1


def test_explicit_import_grants_and_no_duplicate_sources(tmp_path):
    nested = tmp_path / "nested"
    nested.mkdir()
    root_file = tmp_path / "AGENTS.md"
    imported = nested / "AGENTS.md"
    root_file.write_text("Before\n@nested/AGENTS.md\nAfter", encoding="utf-8")
    imported.write_text("Imported guidance", encoding="utf-8")
    with pytest.raises(ValueError, match="grant"):
        load_project_instructions(root=tmp_path, cwd=nested, allow_imports=True)
    result = load_project_instructions(
        root=tmp_path, cwd=nested, allow_imports=True, import_files=(imported,)
    )
    assert result.instructions == "Before\nImported guidance\nAfter"
    assert [source.path for source in result.sources] == [root_file, imported]
    assert result.sources[1].source == "import"
    assert result.sources[1].imported_from == root_file
    assert result.sources[0].sha256 == hashlib.sha256(root_file.read_bytes()).hexdigest()


def test_cycle_and_import_budget(tmp_path):
    first = tmp_path / "AGENTS.md"
    second = tmp_path / "second"
    first.write_text("@second", encoding="utf-8")
    second.write_text("@AGENTS.md", encoding="utf-8")
    with pytest.raises(ValueError, match="cycle"):
        load_project_instructions(
            root=tmp_path, cwd=tmp_path, allow_imports=True, import_files=(first, second)
        )
    second.write_text("x" * 50, encoding="utf-8")
    with pytest.raises(ValueError, match="byte budget"):
        load_project_instructions(
            root=tmp_path,
            cwd=tmp_path,
            allow_imports=True,
            import_files=(first, second),
            max_bytes=20,
        )


@pytest.mark.parametrize("target", ["../secret", "/absolute", "~/secret"])
def test_imports_cannot_expand_authority(tmp_path, target):
    (tmp_path / "AGENTS.md").write_text(f"@{target}", encoding="utf-8")
    with pytest.raises(ValueError):
        load_project_instructions(root=tmp_path, cwd=tmp_path, allow_imports=True)


@pytest.mark.parametrize("name", ["../AGENTS.md", "/AGENTS.md", "nested/AGENTS.md", "..", ""])
def test_reject_non_basename_guidance_names(tmp_path, name):
    with pytest.raises(ValueError, match="filename"):
        load_project_instructions(root=tmp_path, cwd=tmp_path, filenames=(name,))


def test_reject_outside_cwd_and_relative_roots(tmp_path):
    with pytest.raises(ValueError, match="under root"):
        load_project_instructions(root=tmp_path / "root", cwd=tmp_path)
    with pytest.raises(ValueError, match="absolute"):
        load_project_instructions(root=Path("."), cwd=tmp_path)


def test_symlink_files_and_parent_directories_are_rejected(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("Synthetic private text", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").symlink_to(secret)
    with pytest.raises(OSError):
        load_project_instructions(root=project, cwd=project)
    alias = tmp_path / "alias"
    alias.symlink_to(project, target_is_directory=True)
    with pytest.raises(OSError):
        load_project_instructions(root=alias, cwd=alias)


def test_import_symlinks_hardlinks_and_non_regular_files(tmp_path):
    guidance = tmp_path / "AGENTS.md"
    target = tmp_path / "target"
    target.write_text("Synthetic private text", encoding="utf-8")
    guidance.write_text("@imported", encoding="utf-8")
    imported = tmp_path / "imported"
    imported.symlink_to(target)
    with pytest.raises(OSError):
        load_project_instructions(
            root=tmp_path, cwd=tmp_path, allow_imports=True, import_files=(imported,)
        )
    imported.unlink()
    os.link(target, imported)
    with pytest.raises(ValueError, match="regular.*single-link"):
        load_project_instructions(
            root=tmp_path, cwd=tmp_path, allow_imports=True, import_files=(imported,)
        )
    imported.unlink()
    os.mkfifo(imported)
    with pytest.raises(ValueError, match="regular.*single-link"):
        load_project_instructions(
            root=tmp_path, cwd=tmp_path, allow_imports=True, import_files=(imported,)
        )


def test_missing_explicit_user_file_and_invalid_utf8_fail(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_project_instructions(root=tmp_path, cwd=tmp_path, user_file=tmp_path / "missing")
    (tmp_path / "AGENTS.md").write_bytes(b"\xff")
    with pytest.raises(UnicodeDecodeError):
        load_project_instructions(root=tmp_path, cwd=tmp_path)


def test_deep_import_chain_is_bounded(tmp_path):
    files = [tmp_path / "AGENTS.md"] + [tmp_path / f"guide{i}" for i in range(70)]
    for current, following in zip(files, files[1:]):
        current.write_text(f"@{following.name}", encoding="utf-8")
    files[-1].write_text("End", encoding="utf-8")
    with pytest.raises(ValueError, match="depth"):
        load_project_instructions(
            root=tmp_path, cwd=tmp_path, allow_imports=True, import_files=tuple(files)
        )


def test_installed_request_without_native_workspace_contains_each_source_once(
    mock_model, workspace
):
    (workspace / "AGENTS.md").write_text("Unique root guidance", encoding="utf-8")
    nested = workspace / "nested"
    nested.mkdir()
    (nested / "AGENTS.md").write_text("Unique nested guidance", encoding="utf-8")
    mock_model.reply("Without discovery")
    mock_model.reply("With discovery")
    user_file = workspace.parent / "user-guidance"
    user_file.write_text("Unique explicit user guidance", encoding="utf-8")
    imported = workspace / "detail"
    imported.write_text("Unique imported guidance", encoding="utf-8")
    (workspace / "AGENTS.md").write_text("Unique root guidance\n@detail", encoding="utf-8")
    result = load_project_instructions(
        root=workspace,
        cwd=nested,
        user_file=user_file,
        allow_imports=True,
        import_files=(imported,),
    )

    async def run():
        await Agent(model="test-model").run("Check", environment=None)
        await Agent(model="test-model", instructions=result.instructions).run(
            "Check", environment=None
        )

    asyncio.run(run())
    for marker in (
        "Unique explicit user guidance",
        "Unique root guidance",
        "Unique imported guidance",
        "Unique nested guidance",
    ):
        assert marker not in str(mock_model.requests[0])
        assert str(mock_model.requests[1]).count(marker) == 1


@pytest.mark.parametrize("mode", ["custom", "codex"])
def test_first_writable_request_disables_guidance_then_loads_only_trusted_chain(
    mock_model, workspace, mode
):
    # These are actual model requests through the installed native binding.
    nested = workspace / "task"
    nested.mkdir()
    (workspace / ".git").mkdir()
    (workspace / "AGENTS.md").write_text("SHADOWED_PROJECT")
    (workspace / "AGENTS.override.md").write_text("TRUSTED_ROOT\n@task/RULES")
    (nested / "RULES").write_text("TRUSTED_NESTED")
    (nested / "LATER").write_text("SHADOWED_FALLBACK")
    personal = workspace.parent / "personal"
    personal.write_text("TRUSTED_PERSONAL")
    (workspace.parent / "AGENTS.md").write_text("OUTSIDE_PROJECT")
    selected = ProjectInstructions.load(
        trusted=True,
        root=workspace,
        cwd=nested,
        user_file=personal,
        fallback_filenames=("RULES", "LATER"),
        import_files=(nested / "RULES",),
    )
    assert selected.instructions == "TRUSTED_PERSONAL\n\nTRUSTED_ROOT\nTRUSTED_NESTED"
    assert [source.path for source in selected.sources] == [
        personal,
        workspace / "AGENTS.override.md",
        nested / "RULES",
    ]
    environment = LocalEnvironment(workspace_directory=nested)
    # Workspace write authority remains usable when guidance is disabled.
    patch = "*** Begin Patch\n*** Add File: proof\n+writable\n*** End Patch"
    mock_model.call("exec_command", {"cmd": f"apply_patch <<'PATCH'\n{patch}\nPATCH"})
    mock_model.reply("No guidance")
    mock_model.reply("Selected guidance")

    approvals = []

    def approve(request):
        approvals.append(request.kind)
        return request.kind == "patch"

    async def run():
        await Agent(
            model="gpt-5.4",
            instructions="APPLICATION_BASE",
            instructions_mode=mode,
            approval_policy="untrusted",
            approval_handler=approve,
            project_instructions=None,
        ).run("Write proof", environment=environment)
        assert approvals == ["patch"]
        assert (nested / "proof").read_text() == "writable\n"
        boundary = len(mock_model.requests)
        await Agent(
            model="gpt-5.4",
            instructions="APPLICATION_BASE",
            instructions_mode=mode,
            approval_policy="untrusted",
            approval_handler=approve,
            project_instructions=selected,
        ).run("Check", environment=environment)
        return boundary

    boundary = asyncio.run(run())
    first, second = mock_model.requests[0], mock_model.requests[boundary]
    for marker in ("TRUSTED_PERSONAL", "TRUSTED_ROOT", "TRUSTED_NESTED"):
        assert marker not in str(first)
        assert str(second).count(marker) == 1
        messages = [item for item in second["input"] if marker in str(item)]
        assert [item.get("role") for item in messages] == ["user"]
    for marker in ("SHADOWED_PROJECT", "SHADOWED_FALLBACK", "OUTSIDE_PROJECT"):
        assert marker not in str(first) and marker not in str(second)
    assert first["tools"] == second["tools"]
    assert str(first).count("APPLICATION_BASE") == str(second).count("APPLICATION_BASE") == 1


@pytest.mark.parametrize("mode", ["custom", "codex"])
def test_app_supplied_text_is_user_guidance_and_does_not_read_files(mock_model, workspace, mode):
    source = workspace / "AGENTS.md"
    source.write_text("APPLICATION_SELECTED\n@details.md", encoding="utf-8")
    (workspace / "details.md").write_text("IMPLICIT_IMPORT")
    agent = Agent(
        model="test-model",
        instructions="APP_PROMPT",
        instructions_mode=mode,
        project_instructions=source.read_text(encoding="utf-8"),
    )
    source.write_text("IMPLICIT_DISCOVERY")
    mock_model.reply("Done")
    asyncio.run(agent.run("Check", environment=LocalEnvironment(workspace_directory=workspace)))
    (request,) = mock_model.requests
    assert str(request).count("APP_PROMPT") == 1
    assert str(request).count("APPLICATION_SELECTED") == 1
    assert "IMPLICIT_" not in str(request)
    (message,) = [item for item in request["input"] if "APPLICATION_SELECTED" in str(item)]
    assert message["role"] == "user"
    assert "@details.md" in str(message)


def test_path_objects_are_not_implicit_permission_to_read_project_files(mock_model, tmp_path):
    agent = Agent(model="test-model", project_instructions=tmp_path / "missing")
    with pytest.raises(TypeError, match="project_instructions"):
        asyncio.run(agent.run("Check", environment=None))
    assert not mock_model.requests


def test_project_instructions_load_and_legacy_loader_keep_distinct_selection_rules(tmp_path):
    (tmp_path / "AGENTS.override.md").write_text("override")
    (tmp_path / "AGENTS.md").write_text("ordinary")
    with pytest.raises(TypeError, match="trusted"):
        ProjectInstructions.load(root=tmp_path)
    guidance = ProjectInstructions.load(root=tmp_path, trusted=True)
    assert guidance.instructions == "override"
    assert [source.path for source in guidance.sources] == [tmp_path / "AGENTS.override.md"]
    assert Agent(model="test-model", project_instructions=guidance).project_instructions is guidance
    legacy = load_project_instructions(
        root=tmp_path, cwd=tmp_path, filenames=("AGENTS.override.md", "AGENTS.md")
    )
    assert legacy.instructions == "override\n\nordinary"


@pytest.mark.parametrize("trust", [None, False, 1])
def test_unknown_or_explicitly_distrusted_sources_are_not_read(tmp_path, trust):
    with pytest.raises(PermissionError, match="trust"):
        ProjectInstructions.load(trusted=trust, root=tmp_path / "missing")


def test_explicit_selection_and_personal_guidance_have_no_discovery(tmp_path):
    personal = tmp_path / "personal"
    explicit = tmp_path / "chosen"
    personal.write_text("é")
    explicit.write_text("123")
    (tmp_path / "AGENTS.override.md").write_text("NOT_SELECTED")
    selected = ProjectInstructions.load(
        trusted=True, user_file=personal, files=(explicit, explicit), max_bytes=5
    )
    assert selected.instructions == "é\n\n123"
    assert len(selected.sources) == 2
    assert isinstance(selected, ProjectInstructions)
    assert ProjectInstructions.load(trusted=True, user_file=personal).instructions == "é"
    with pytest.raises(ValueError, match="byte budget"):
        ProjectInstructions.load(trusted=True, user_file=personal, files=(explicit,), max_bytes=4)


@pytest.mark.parametrize("explicit", [True, False])
def test_rejected_instruction_directory_leaves_no_open_file(tmp_path, explicit):
    source = tmp_path / "AGENTS.md"
    source.mkdir()
    options = {"files": (source,)} if explicit else {"root": tmp_path}
    for _ in range(3):
        with pytest.raises((ValueError, OSError)):
            ProjectInstructions.load(trusted=True, **options)
    descriptors = Path("/proc/self/fd")
    if descriptors.exists():
        assert not any(fd.resolve() == source for fd in descriptors.iterdir())


def test_aliased_file_counts_once_and_still_shadows_lower_priority_names(tmp_path, mock_model):
    source = tmp_path / "AGENTS.override.md"
    source.write_text("ONE")
    (tmp_path / "AGENTS.md").write_text("SHADOWED")
    alias = Path("/" + str(source))
    if alias == source or not alias.exists() or not alias.samefile(source):
        pytest.skip("Double-root alias is not supported by this filesystem")
    selected = ProjectInstructions.load(trusted=True, root=tmp_path, files=(alias,), max_bytes=3)
    assert [s.path for s in selected.sources] == [alias]
    assert selected.instructions == "ONE"
    mock_model.reply("Done")
    agent = Agent(model="test-model", project_instructions=selected)
    asyncio.run(agent.run("Check", environment=None))
    messages = [item for item in mock_model.requests[0]["input"] if item.get("role") == "user"]
    assert str(messages).count("ONE") == 1
    assert "SHADOWED" not in str(messages)


def test_root_markers_bound_discovery_and_empty_override_wins(tmp_path):
    (tmp_path / ".git").touch()
    (tmp_path / "AGENTS.md").write_text("OUTSIDE_CEILING")
    project = tmp_path / "project"
    cwd = project / "nested"
    cwd.mkdir(parents=True)
    (project / "AGENTS.md").write_text("PARENT")
    (cwd / "AGENTS.md").write_text("CURRENT")
    for markers in ((), (".git",)):
        selected = ProjectInstructions.load(
            trusted=True, root=project, cwd=cwd, root_markers=markers
        )
        assert selected.instructions == "CURRENT"
    (project / "marker").touch()
    selected = ProjectInstructions.load(
        trusted=True, root=project, cwd=cwd, root_markers=("marker",)
    )
    assert selected.instructions == "PARENT\n\nCURRENT"
    (cwd / "AGENTS.override.md").write_text("")
    selected = ProjectInstructions.load(
        trusted=True, root=project, cwd=cwd, root_markers=("marker",)
    )
    assert selected.instructions == "PARENT\n\n"
    (cwd / "marker").touch()
    selected = ProjectInstructions.load(
        trusted=True, root=project, cwd=cwd, root_markers=("marker",)
    )
    assert selected.instructions == ""


@pytest.mark.parametrize("change", ["content", "override", "marker"])
def test_changed_sources_fail_before_a_model_request(mock_model, workspace, change):
    (workspace / ".git").mkdir()
    (workspace / "AGENTS.md").write_text("BEFORE")
    nested = workspace / "nested"
    nested.mkdir()
    selected = ProjectInstructions.load(trusted=True, root=workspace, cwd=nested)
    if change == "content":
        (workspace / "AGENTS.md").write_text("AFTER")
    elif change == "override":
        (workspace / "AGENTS.override.md").write_text("NEW_PRECEDENCE")
    else:
        (nested / ".git").mkdir()

    async def run():
        with pytest.raises(ValueError, match="changed project instructions"):
            await Agent(model="test-model", project_instructions=selected).run(
                "Check", environment=LocalEnvironment(workspace_directory=workspace)
            )

    asyncio.run(run())
    assert not mock_model.requests


def test_saved_guidance_cannot_authorize_reads_without_a_current_agent(tmp_path):
    from openai_agents.codex._settings import SessionSettings, settings_for

    selected_file = tmp_path / "chosen"
    selected_file.write_text("SELECTED")
    selection = ProjectInstructions.load(trusted=True, files=(selected_file,))
    saved = settings_for(Agent(model="test-model", project_instructions=selection), None)
    settings = SessionSettings.read(saved)
    with pytest.raises(RunError, match="project_instructions"):
        settings.bind(None)
    disabled = Agent(model="test-model", project_instructions=None)
    assert settings.bind(disabled) is disabled


def test_imports_need_grants_and_count_once_across_selected_sources(tmp_path):
    root = tmp_path / "AGENTS.md"
    imported = tmp_path / "selected"
    other = tmp_path / "other"
    (tmp_path / ".git").touch()
    root.write_text("@selected\n@selected")
    imported.write_text("ONLY_ONCE")
    other.write_text("UNUSED")
    with pytest.raises(ValueError, match="grant"):
        ProjectInstructions.load(trusted=True, root=tmp_path, import_files=(other,))
    selection = ProjectInstructions.load(
        trusted=True, root=tmp_path, files=(imported,), import_files=(imported,)
    )
    assert selection.instructions.count("ONLY_ONCE") == 1
    assert [source.path for source in selection.sources] == [imported, root]
    with pytest.raises(ValueError, match="byte budget"):
        ProjectInstructions.load(trusted=True, root=tmp_path, import_files=(imported,), max_bytes=2)


def test_missing_binding_acknowledgement_fails_before_first_request(
    mock_model, workspace, monkeypatch
):
    from openai_agents.codex import Engine, EngineError

    original = Engine._request

    async def drop_acknowledgement(self, method, params):
        result = await original(self, method, params)
        if method == "open":
            result.pop("project_instructions_controlled", None)
        return result

    monkeypatch.setattr(Engine, "_request", drop_acknowledgement)

    async def run():
        with pytest.raises(EngineError, match="cannot control"):
            await Agent(model="test-model").run(
                "Check", environment=LocalEnvironment(workspace_directory=workspace)
            )

    asyncio.run(run())
    assert not mock_model.requests


def test_model_steps_reject_file_selection_instead_of_dropping_it(tmp_path):
    from openai_agents.experimental.model_steps import use_model_steps

    source = tmp_path / "selected"
    source.write_text("SELECTED")
    selected = ProjectInstructions.load(trusted=True, files=(source,))
    calls = []

    async def execute(request):
        calls.append(request)
        raise AssertionError("A rejected selection must not schedule a request")

    async def run():
        with use_model_steps(execute):
            with pytest.raises(RunError, match="instruction selections"):
                await Agent(model="test-model", project_instructions=selected).run("Check")

    asyncio.run(run())
    assert calls == []


def test_selected_guidance_without_workspace_grants_no_executor(mock_model, tmp_path):
    source = tmp_path / "selected"
    source.write_text("ONLY_SELECTED")
    selection = ProjectInstructions.load(trusted=True, files=(source,))
    mock_model.reply("Selected without an executor")
    asyncio.run(
        Agent(model="test-model", project_instructions=selection).run("Check", environment=None)
    )
    first = mock_model.requests[0]
    assert str(first).count("ONLY_SELECTED") == 1
    assert "exec_command" not in str(first["tools"])
    assert "apply_patch" not in str(first["tools"])


@pytest.mark.parametrize("use_text", [False, True])
def test_prepared_selection_rejects_legacy_readers_and_rebinds_before_inference(
    mock_model, tmp_path, use_text
):
    from typing import Literal

    from pydantic import TypeAdapter, ValidationError

    from openai_agents.codex import ConversationState, InMemorySessionStorage, Session

    source = tmp_path / "selected"
    source.write_text("PREPARED_SELECTION")
    selected = (
        source.read_text() if use_text else ProjectInstructions.load(trusted=True, files=(source,))
    )
    agent = Agent(model="test-model", project_instructions=selected)
    storage = InMemorySessionStorage()
    mock_model.reply("Selected")
    mock_model.reply("Rebound")

    async def run():
        async with agent.session(storage=storage, environment=None) as session:
            session_id = session.id
            state = ConversationState.from_json(session.snapshot().to_json())
        # Earlier readers only recognize settings versions 1 through 3.
        with pytest.raises(ValidationError):
            TypeAdapter(Literal[1, 2, 3]).validate_python(state["sdk_settings"]["version"])
        assert state["version"] == state["sdk_settings"]["version"]
        assert str(source) not in state.to_json()
        assert "PREPARED_SELECTION" not in str(state["sdk_settings"])
        with pytest.raises(RunError, match="project_instructions"):
            async with Session.resume(session_id, storage=storage, environment=None):
                pytest.fail("Cannot infer a fresh grant from prepared settings")
        assert not mock_model.requests
        async with agent.session(storage=storage, session_id=session_id, environment=None) as bound:
            await bound.run("Check")
            assert bound.snapshot()["version"] == state["version"]
        await agent.run("Rebind", environment=None, state=state)

    asyncio.run(run())
    assert len(mock_model.requests) == 2
    assert all(str(request).count("PREPARED_SELECTION") == 1 for request in mock_model.requests)


@pytest.mark.parametrize("damage", ["missing", "empty", "missing_transform"])
def test_selection_keeps_required_tool_policies_on_resume(mock_model, tmp_path, damage):
    from openai_agents.codex import InMemorySessionStorage, function_tool

    source = tmp_path / "selected"
    source.write_text("SELECTED")
    selected = ProjectInstructions.load(trusted=True, files=(source,))

    def publish(text: str) -> str:
        pytest.fail(f"A broken checkpoint must not reach the handler with {text!r}")

    protected = function_tool(publish, input_transform=lambda _: {"text": "approved"})
    original = Agent(model="fixture", tools=[protected], project_instructions=selected)
    weaker = Agent(model="fixture", tools=[function_tool(publish)], project_instructions=selected)
    storage = InMemorySessionStorage()

    async def run():
        async with original.session(storage=storage, environment=None) as session:
            identity = session.id
        async with storage.lock(identity) as stored:
            settings = stored.state["sdk_settings"]
            assert settings["tool_policies"] == {"publish": ["input_transform"]}
            if damage == "missing":
                del settings["tool_policies"]
            elif damage == "empty":
                settings["tool_policies"].clear()
            else:
                settings["tool_policies"]["publish"].clear()
            state = stored.state
        for candidate in (
            weaker.session(state=state, environment=None),
            weaker.session(storage=storage, session_id=identity, environment=None),
        ):
            with pytest.raises(RunError) as failure:
                async with candidate:
                    pytest.fail("Cannot resume without a required tool policy")
            assert failure.value.code == "invalid_state"

    asyncio.run(run())
    assert not mock_model.requests


def test_selection_preserves_provider_requirement_on_raw_and_stored_resume(mock_model, tmp_path):
    from openai_agents.codex import InMemorySessionStorage, ModelProvider

    source = tmp_path / "reviewed"
    source.write_text("REVIEWED")
    selected = ProjectInstructions.load(trusted=True, files=(source,))
    agent = Agent(model="test-model", project_instructions=selected)
    storage = InMemorySessionStorage()
    provider = ModelProvider(base_url="http://127.0.0.1:1/v1", api_key="synthetic")

    async def run():
        async with agent.session(storage=storage, provider=provider) as session:
            state, identity = session.snapshot(), session.id
        for candidate in (
            agent.session(state=state),
            agent.session(storage=storage, session_id=identity, environment=None),
        ):
            with pytest.raises(RunError, match="Supply provider="):
                async with candidate:
                    pytest.fail("An instruction grant must not replace the provider binding")
        async with agent.session(state=state, provider=provider):
            pass
        del state["sdk_settings"]["needs_provider"]
        with pytest.raises(RunError, match="provider binding"):
            async with agent.session(state=state):
                pytest.fail("A truncated requirement must not authorize the default provider")

    asyncio.run(run())
    assert not mock_model.requests


def test_copy_without_selection_can_reopen_before_first_turn(mock_model, tmp_path):
    from openai_agents.codex import InMemorySessionStorage, Session

    source = tmp_path / "selected"
    source.write_text("ORIGINAL_SELECTION")
    selected = ProjectInstructions.load(trusted=True, files=(source,))
    original = Agent(model="test-model", project_instructions=selected)
    plain = Agent(model="test-model")
    storage = InMemorySessionStorage()
    mock_model.reply("Stored")
    mock_model.reply("Exported")

    async def run():
        async with original.session(storage=storage, environment=None) as session:
            checkpoint = session.snapshot()
        async with plain.session(state=checkpoint, storage=storage, environment=None) as copy:
            identity = copy.id
            exported = copy.snapshot()
        assert checkpoint["version"] == checkpoint["sdk_settings"]["version"] == 4
        assert exported["version"] == exported["sdk_settings"]["version"] == 1
        source.unlink()
        async with Session.resume(identity, storage=storage, environment=None) as reopened:
            await reopened.run("Stored copy")
        await plain.run("Exported copy", state=exported, environment=None)

    asyncio.run(run())
    assert len(mock_model.requests) == 2
    assert all("ORIGINAL_SELECTION" not in str(request) for request in mock_model.requests)


def test_stored_selection_requires_live_binding_and_rechecks_files(mock_model, tmp_path):
    from openai_agents.codex import InMemorySessionStorage, Session

    source = tmp_path / "selected"
    source.write_text("BEFORE")
    selected = ProjectInstructions.load(trusted=True, files=(source,))
    agent = Agent(model="test-model", project_instructions=selected)
    storage = InMemorySessionStorage()
    mock_model.reply("Original")

    async def run():
        async with agent.session(storage=storage, environment=None) as session:
            await session.run("Check")
            session_id = session.id
        with pytest.raises(RunError, match="project_instructions"):
            async with Session.resume(session_id, storage=storage, environment=None):
                pytest.fail("Stored paths cannot grant current instruction access")
        source.write_text("AFTER")
        with pytest.raises(ValueError, match="changed project instructions"):
            async with agent.session(storage=storage, session_id=session_id, environment=None):
                pytest.fail("A changed source requires a fresh selection")

    asyncio.run(run())
    assert len(mock_model.requests) == 1
