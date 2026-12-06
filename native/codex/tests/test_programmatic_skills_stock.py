"""Exercise programmatic skills through the installed native runtime.

A synthetic model receives requests from a real Session and execution server.
These tests verify the skill catalog and activation of the selected source.
"""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager

import pytest

from openai_agents.codex import Agent, LocalEnvironment, RunError, local_sandbox
from openai_agents.codex.extensions.skills import Skill, SkillBundle, SkillBundles


def reviewed_bundle(source, *, marker, directory):
    from openai_agents.classic.sandbox.entries import File

    files = {
        "SKILL.md": (
            "---\nname: guide\ndescription: Reviewed project guide.\n---\n"
            f"{marker}\nThe supporting file is references/rule.txt.\n"
        ).encode(),
        "references/rule.txt": f"{marker}_REFERENCE".encode(),
        "assets/data.bin": b"\x00\xffREVIEWED_ASSET",
    }
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    if directory:
        for name, data in files.items():
            target = source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        (source / "unreviewed.txt").write_text("UNREVIEWED_HOST_SOURCE")
        bundle = SkillBundle.directory(
            source, name="guide", description="Reviewed project guide.", reviewed=digests
        )
    else:
        bundle = SkillBundle.inline(
            Skill(
                name="guide",
                description="Reviewed project guide.",
                content=files["SKILL.md"],
                references={"rule.txt": File(content=files["references/rule.txt"])},
                assets={"data.bin": File(content=files["assets/data.bin"])},
            ),
            reviewed=digests,
        )
    return bundle, files


@asynccontextmanager
async def selected_session(root, remote):
    # The same-host exec-server makes its executor filesystem observable without
    # adding a host filesystem reader or shell tool to the model's tool grant.
    agent = Agent(model="fixture-model", subagents=False)
    if remote:
        async with local_sandbox(root) as executor:
            async with agent.session(environment=executor) as session:
                yield session
    else:
        async with agent.session(environment=LocalEnvironment(workspace_directory=root)) as session:
            yield session


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
@pytest.mark.parametrize("directory", [False, True], ids=["inline", "directory"])
def test_stock_typed_skill_activates_in_selected_executor(
    mock_model, tmp_path, monkeypatch, remote, directory
):
    host = tmp_path / "application-host"
    executor = tmp_path / "selected-executor"
    host.mkdir()
    executor.mkdir()
    monkeypatch.chdir(host)
    source = tmp_path / "reviewed-source"
    bundle, files = reviewed_bundle(
        source, marker="GUIDE_SELECTED_NATIVE_BODY", directory=directory
    )
    registry = SkillBundles({"admin/guide": bundle}, policy=lambda _: "allow")
    selected = registry.select("guide", path="admin/guide")
    catalog = [{"source": "admin/guide", "description": "Reviewed project guide."}]
    assert registry.discover() == catalog
    assert not list(executor.iterdir())
    mock_model.reply("Selected native skill")

    async def run():
        async with selected_session(executor, remote) as session:
            receipt = await registry.materialize(
                selected.path, session=session, owner=lambda: "synthetic-tenant"
            )
            assert registry.discover() == catalog
            assert receipt.source == selected.path
            for name, expected in files.items():
                assert (executor / receipt.path / name).read_bytes() == expected
            assert not (executor / receipt.path / "unreviewed.txt").exists()
            assert not (host / receipt.path).exists()
            # The user text contains no skill body, file contents or dollar-name invocation.
            result = await session.run(["Apply the selected guide.", selected])
            assert result.final_output == "Selected native skill"

    asyncio.run(asyncio.wait_for(run(), 30))
    assert len(mock_model.requests) == 1
    sent = json.dumps(mock_model.requests[0]["input"])
    assert "GUIDE_SELECTED_NATIVE_BODY" in sent
    assert "UNREVIEWED_HOST_SOURCE" not in sent
    assert not list(host.glob(".sdk_skill_*"))


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
def test_stock_duplicate_names_activate_only_the_explicit_path(mock_model, tmp_path, remote):
    first, _ = reviewed_bundle(tmp_path / "first", marker="GUIDE_FIRST_BODY", directory=False)
    second, _ = reviewed_bundle(tmp_path / "second", marker="GUIDE_SECOND_BODY", directory=False)
    registry = SkillBundles(
        {"legacy/guide": first, "plugin/guide": second}, policy=lambda _: "allow"
    )
    with pytest.raises(ValueError, match="exact"):
        registry.select("guide")
    mock_model.reply("First exact source")
    mock_model.reply("Second exact source")

    async def run():
        for index, source in enumerate(("legacy/guide", "plugin/guide")):
            root = tmp_path / f"executor-{index}"
            root.mkdir()
            # Fresh sessions keep previously released skill text out of the oracle.
            async with selected_session(root, remote) as session:
                for path in ("legacy/guide", "plugin/guide"):
                    await registry.materialize(
                        path, session=session, owner=lambda: "synthetic-tenant"
                    )
                await session.run(
                    ["Apply the selected guide.", registry.select("guide", path=source)]
                )

    asyncio.run(asyncio.wait_for(run(), 30))
    first_sent, second_sent = (json.dumps(request["input"]) for request in mock_model.requests)
    assert "GUIDE_FIRST_BODY" in first_sent and "GUIDE_SECOND_BODY" not in first_sent
    assert "GUIDE_SECOND_BODY" in second_sent and "GUIDE_FIRST_BODY" not in second_sent


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
def test_stock_cached_selection_rechecks_current_source_grant(mock_model, tmp_path, remote):
    bundle, _ = reviewed_bundle(tmp_path / "source", marker="GUIDE_REVOKED_BODY", directory=False)
    allowed = True
    registry = SkillBundles(
        {"admin/guide": bundle}, policy=lambda _: "allow" if allowed else "deny"
    )
    selected = registry.select("guide", path="admin/guide")
    root = tmp_path / "executor"
    root.mkdir()
    mock_model.reply("First authorized invocation")
    mock_model.reply("Plain turn after revocation")

    async def run():
        nonlocal allowed
        async with selected_session(root, remote) as session:
            await registry.materialize(
                selected.path, session=session, owner=lambda: "synthetic-tenant"
            )
            await session.run(["Apply the selected guide.", selected])
            allowed = False
            with pytest.raises((PermissionError, RunError)):
                await session.run(["Apply it again.", selected])
            assert len(mock_model.requests) == 1
            result = await session.run("Continue without a skill selection.")
            assert result.final_output == "Plain turn after revocation"
            assert len(mock_model.requests) == 2

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
def test_stock_changed_executor_reference_rejects_before_inference(mock_model, tmp_path, remote):
    bundle, _ = reviewed_bundle(tmp_path / "source", marker="GUIDE_TRUSTED_BODY", directory=False)
    registry = SkillBundles({"admin/guide": bundle}, policy=lambda _: "allow")
    selected = registry.select("guide", path="admin/guide")
    root = tmp_path / "executor"
    root.mkdir()
    mock_model.reply("Plain turn after changed executor files")

    async def run():
        async with selected_session(root, remote) as session:
            receipt = await registry.materialize(
                selected.path, session=session, owner=lambda: "synthetic-tenant"
            )
            (root / receipt.path / "references/rule.txt").write_text("CHANGED_EXECUTOR_BYTES")
            with pytest.raises((PermissionError, ValueError, RunError)) as rejected:
                await session.run(["Apply the selected guide.", selected])
            if isinstance(rejected.value, RunError):
                # An unsupported-input error does not establish source validation.
                assert rejected.value.code == "skill_unavailable"
            assert not mock_model.requests
            result = await session.run("Continue without a skill selection.")
            assert result.final_output == "Plain turn after changed executor files"
            assert len(mock_model.requests) == 1

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
def test_stock_rejects_a_skill_path_the_renderer_would_truncate(mock_model, tmp_path, remote):
    root = tmp_path / "executor"
    root.mkdir()
    while len(str(root).encode()) + 121 < 1000:
        root = root / ("é" * 60)
        root.mkdir()
    root = root / ("z" * max(1, 1000 - len(str(root).encode()) - 1))
    root.mkdir()
    assert len(str(root).encode()) >= 1000
    bundle, _ = reviewed_bundle(tmp_path / "source", marker="GUIDE_LONG_PATH", directory=False)
    registry = SkillBundles({"admin/guide": bundle}, policy=lambda _: "allow")

    async def run():
        async with selected_session(root, remote) as session:
            with pytest.raises(RunError, match="1024.*byte"):
                await registry.materialize("admin/guide", session=session, owner=lambda: "tenant")

    asyncio.run(asyncio.wait_for(run(), 30))
    assert not list(root.glob(".sdk_skill_*"))
    assert not mock_model.requests


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
def test_stock_replacement_preserves_sibling_selection_and_workspace_files(
    mock_model, tmp_path, remote
):
    first, _ = reviewed_bundle(tmp_path / "first", marker="GUIDE_REPLACED", directory=False)
    sibling, _ = reviewed_bundle(
        tmp_path / "sibling", marker="GUIDE_SURVIVING_SIBLING", directory=False
    )
    registry = SkillBundles(
        {"admin/guide": first, "plugin/guide": sibling}, policy=lambda _: "allow"
    )
    root = tmp_path / "executor"
    root.mkdir()
    mock_model.reply("Selected surviving sibling")

    async def run():
        async with selected_session(root, remote) as session:
            old = await registry.materialize("admin/guide", session=session, owner=lambda: "tenant")
            await registry.materialize("plugin/guide", session=session, owner=lambda: "tenant")
            for _ in range(3):
                await registry.materialize("admin/guide", session=session, owner=lambda: "tenant")
            assert (root / old.path / "SKILL.md").is_file()
            await session.run(registry.select("guide", path="plugin/guide"))

    asyncio.run(asyncio.wait_for(run(), 30))
    sent = json.dumps(mock_model.requests[0]["input"])
    assert "GUIDE_SURVIVING_SIBLING" in sent and "GUIDE_REPLACED" not in sent
