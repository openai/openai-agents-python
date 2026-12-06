"""Exercise programmatic skills through the installed native runtime.

A synthetic model receives requests from a real Session and execution server.
These tests verify the skill catalog and activation of the selected source.
"""

import asyncio
import ctypes
import hashlib
import json
import os
import struct
import sys
from contextlib import asynccontextmanager, contextmanager, nullcontext

import pytest

from openai_agents.codex import (
    Agent,
    EngineError,
    LocalEnvironment,
    RunError,
    function_tool,
    local_sandbox,
)
from openai_agents.codex.extensions.skills import Skill, SkillBundle, SkillBundles


@contextmanager
def workspace_creations(root):
    # The kernel retains these events even if a copy is removed before observation.
    # This watches the real selected filesystem, not the SDK transport or provider.
    if sys.platform != "linux":
        pytest.skip("The filesystem publication probe requires Linux inotify")
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
    assert fd >= 0
    try:
        assert libc.inotify_add_watch(fd, os.fsencode(root), 0x100 | 0x80) >= 0

        def collect():
            names = []
            while True:
                try:
                    events = os.read(fd, 65536)
                except BlockingIOError:
                    return names
                offset = 0
                while offset < len(events):
                    _, _, _, length = struct.unpack_from("iIII", events, offset)
                    name = events[offset + 16 : offset + 16 + length].split(b"\0", 1)[0]
                    if name.startswith(b".sdk_skill_"):
                        names.append(os.fsdecode(name))
                    offset += 16 + length

        yield collect
    finally:
        os.close(fd)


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
async def selected_session(root, remote, *, tools=()):
    # The same-host exec-server makes its executor filesystem observable without
    # adding an SDK tool for arbitrary file reads.
    agent = Agent(model="fixture-model", subagents=False, tools=list(tools))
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
    mock_model.call("observe_files", {})
    mock_model.reply("Selected native skill")

    async def run():
        observed = {}

        @function_tool
        async def observe_files() -> str:
            # The callback observes the live turn before the model completes it.
            path = executor / receipt.path
            observed.update(
                (item.relative_to(path).as_posix(), item.read_bytes())
                for item in path.rglob("*")
                if item.is_file()
            )
            return "Observed"

        async with selected_session(executor, remote, tools=[observe_files]) as session:
            receipt = await registry.materialize(
                selected.path, session=session, owner=lambda: "synthetic-tenant"
            )
            assert registry.discover() == catalog
            assert receipt.source == selected.path
            assert set(receipt.files) == set(files)
            assert not (executor / receipt.path).exists()
            assert not (host / receipt.path).exists()
            # The user text contains no skill body, file contents or dollar-name invocation.
            result = await session.run(["Apply the selected guide.", selected])
            assert result.final_output == "Selected native skill"
            assert observed == files
            assert not (executor / receipt.path).exists()

    asyncio.run(asyncio.wait_for(run(), 30))
    assert len(mock_model.requests) == 2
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
            assert not list(root.glob(".sdk_skill_*"))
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
            # A caller has claimed the previously released destination. Do not
            # overwrite its files or remove it on the failed activation.
            reserved = root / receipt.path / "references/rule.txt"
            reserved.parent.mkdir(parents=True)
            reserved.write_text("CHANGED_EXECUTOR_BYTES")
            with pytest.raises((PermissionError, ValueError, RunError)) as rejected:
                await session.run(["Apply the selected guide.", selected])
            if isinstance(rejected.value, RunError):
                # An unsupported-input error does not establish source validation.
                assert rejected.value.code == "skill_unavailable"
            assert not mock_model.requests
            assert reserved.read_text() == "CHANGED_EXECUTOR_BYTES"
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
            assert not (root / old.path).exists()
            assert not list(root.glob(".sdk_skill_*"))
            await session.run(registry.select("guide", path="plugin/guide"))
            assert not list(root.glob(".sdk_skill_*"))

    asyncio.run(asyncio.wait_for(run(), 30))
    sent = json.dumps(mock_model.requests[0]["input"])
    assert "GUIDE_SURVIVING_SIBLING" in sent and "GUIDE_REPLACED" not in sent


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
@pytest.mark.parametrize("released", [0, 1], ids=["after-mkdir", "after-first-write"])
def test_revocation_blocks_unsent_skill_files(mock_model, workspace, remote, released):
    bundle, files = reviewed_bundle(workspace, marker="REVOKED_DURING_COPY", directory=False)
    staged = None
    observed = None

    def policy(_):
        nonlocal observed
        # Directory creation and file publication change this live policy. Inspect the
        # actual executor while the SDK waits for approval, before cleanup can run.
        if staged is not None and staged.is_dir():
            visible = {path for path in files if (staged / path).is_file()}
            if len(visible) >= released:
                observed = visible
                return "deny"
        return "allow"

    registry = SkillBundles({"team/guide": bundle}, policy=policy)

    async def run():
        nonlocal staged
        async with selected_session(workspace, remote) as session:
            receipt = await registry.materialize(
                "team/guide", session=session, owner=lambda: "tenant"
            )
            staged = workspace / receipt.path
            with pytest.raises(RunError) as denied:
                await session.run(registry.select("guide"))
            assert denied.value.code == "skill_authorization_denied"
            assert observed is not None and len(observed) == released
            assert not staged.exists()
            assert not mock_model.requests
            mock_model.reply("Plain turn")
            assert (await session.run("Continue")).final_output == "Plain turn"

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
def test_revoke_during_admission_cleans_files_before_next_plain_turn(mock_model, workspace, remote):
    bundle, files = reviewed_bundle(workspace, marker="REVOKED_AT_ADMISSION", directory=False)
    staged = None

    def owner():
        # The final application check runs after the selected executor readback.
        if staged is not None and all((staged / path).is_file() for path in files):
            return "other"
        return "tenant"

    registry = SkillBundles({"team/guide": bundle}, policy=lambda _: "allow")
    mock_model.reply("Plain turn")

    async def run():
        nonlocal staged
        async with selected_session(workspace, remote) as session:
            receipt = await registry.materialize("team/guide", session=session, owner=owner)
            staged = workspace / receipt.path
            with pytest.raises(RunError) as denied:
                await session.run(registry.select("guide"))
            assert denied.value.code == "skill_authorization_denied"
            assert not mock_model.requests
            assert not staged.exists()
            assert (await session.run("Continue")).final_output == "Plain turn"

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
def test_cancelled_skill_cannot_be_read_from_reused_executor(mock_model, workspace, remote):
    bundle, files = reviewed_bundle(workspace, marker="CANCELLED_SKILL", directory=False)
    registry = SkillBundles({"team/guide": bundle}, policy=lambda _: "allow")
    mock_model.call("hold", {})
    mock_model.call("check_workspace", {})
    mock_model.reply("New session")

    async def run():
        started = asyncio.Event()
        leftovers = []

        @function_tool
        async def hold() -> str:
            started.set()
            await asyncio.Future()
            return "Unused"

        @function_tool
        async def check_workspace() -> str:
            leftovers.extend(workspace.glob(".sdk_skill_*"))
            return "Checked"

        # Keep the same executor connection alive across both agent sessions.
        environment = (
            local_sandbox(workspace)
            if remote
            else nullcontext(LocalEnvironment(workspace_directory=workspace))
        )
        async with environment as executor:
            agent = Agent(model="fixture-model", subagents=False, tools=[hold, check_workspace])
            async with agent.session(environment=executor) as session:
                receipt = await registry.materialize(
                    "team/guide", session=session, owner=lambda: "tenant"
                )
                task = asyncio.create_task(session.run(registry.select("guide")))
                try:
                    await asyncio.wait_for(started.wait(), 10)
                    assert (workspace / receipt.path / "SKILL.md").read_bytes() == files["SKILL.md"]
                finally:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                assert not (workspace / receipt.path).exists()
            async with agent.session(environment=executor) as other:
                assert (await other.run("Check the workspace")).final_output == "New session"
                assert not leftovers

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
@pytest.mark.parametrize("redirect", [False, True], ids=["replacement", "symlink"])
def test_uncertain_cleanup_preserves_foreign_files_and_closes_session(
    mock_model, workspace, remote, redirect
):
    bundle, _ = reviewed_bundle(workspace, marker="REPLACED_FILE", directory=False)
    registry = SkillBundles({"team/guide": bundle}, policy=lambda _: "allow")
    caller = workspace / "caller.txt"
    caller.write_text("Caller data")
    mock_model.call("replace_file", {})
    mock_model.reply("Done")

    async def run():
        @function_tool
        async def replace_file() -> str:
            target.unlink()
            if redirect:
                target.symlink_to(caller)
            else:
                target.write_text("Replacement")
            (target.parent / "extra.txt").write_text("Caller file")
            return "Replaced"

        async with selected_session(workspace, remote, tools=[replace_file]) as session:
            receipt = await registry.materialize(
                "team/guide", session=session, owner=lambda: "tenant"
            )
            staged = workspace / receipt.path
            target = staged / "references/rule.txt"
            with pytest.raises(RunError) as failed:
                await session.run(registry.select("guide"))
            assert failed.value.code == "skill_cleanup_failed"
            assert "Discard" in str(failed.value)
            assert caller.read_text() == "Caller data"
            if redirect:
                assert target.is_symlink()
            else:
                assert target.read_text() == "Replacement"
            assert (target.parent / "extra.txt").read_text() == "Caller file"
            assert not (staged / "SKILL.md").exists()
            assert not (staged / "assets/data.bin").exists()
            with pytest.raises(EngineError, match="closed"):
                await session.run("Do not reuse this workspace")

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
@pytest.mark.parametrize("directory", [False, True], ids=["inline", "directory"])
def test_unselected_materialization_never_publishes_files(mock_model, tmp_path, remote, directory):
    source = tmp_path / "private-source"
    executor = tmp_path / "executor"
    executor.mkdir()
    bundle, _ = reviewed_bundle(source, marker="PRIVATE_UNSELECTED", directory=directory)
    registry = SkillBundles({"team/guide": bundle}, policy=lambda _: "allow")

    async def run():
        async with selected_session(executor, remote) as session:
            with workspace_creations(executor) as created:
                for _ in range(2):
                    receipt = await registry.materialize(
                        "team/guide", session=session, owner=lambda: "tenant"
                    )
                    assert not (executor / receipt.path).exists()
                assert not created()
            assert not mock_model.requests

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("authority", ["owner", "policy"])
def test_final_denial_never_publishes_files(
    mock_model, tmp_path, monkeypatch, remote, stream, authority
):
    from openai_agents.codex.extensions.skills import _SkillTurn

    bundle, _ = reviewed_bundle(
        tmp_path / "private-source", marker="PRIVATE_DENIED", directory=False
    )
    executor = tmp_path / "executor"
    executor.mkdir()
    principal = "tenant"
    allowed = True
    registry = SkillBundles({"team/guide": bundle}, policy=lambda _: "allow" if allowed else "deny")
    request = _SkillTurn.request
    observed = []

    async def revoke_at_authorization(self, session):
        parts, authorize = await request(self, session)

        async def revoke(revalidate_sources=True):
            nonlocal principal, allowed
            # Only the app callback is controlled; executor operations remain real.
            observed.extend(created())
            if authority == "owner":
                principal = "other"
            else:
                allowed = False
            await authorize(revalidate_sources)

        return parts, revoke

    monkeypatch.setattr(_SkillTurn, "request", revoke_at_authorization)

    async def run():
        nonlocal created
        async with selected_session(executor, remote) as session:
            await registry.materialize("team/guide", session=session, owner=lambda: principal)
            with workspace_creations(executor) as created:
                with pytest.raises(RunError) as denied:
                    if stream:
                        async for _ in session.stream(registry.select("guide")):
                            pass
                    else:
                        await session.run(registry.select("guide"))
                assert denied.value.code == "skill_authorization_denied"
                observed.extend(created())
                assert not observed
            assert not mock_model.requests
            mock_model.reply("Plain turn after denial")
            assert (await session.run("Continue")).final_output == "Plain turn after denial"

    created = None
    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
def test_executor_process_can_retain_filesystem_authority_between_turns(
    mock_model, workspace, remote
):
    # A real native command remains alive after its first turn returns. The SDK
    # cannot turn this workspace into another principal's isolation boundary.
    mock_model.call(
        "exec_command",
        {
            "cmd": "printf ready > observer-ready; "
            "while [ ! -f observer-release ]; do sleep 0.01; done; "
            "cp observer-release observer-copy",
            "yield_time_ms": 1,
        },
    )
    mock_model.reply("Process retained")

    async def run():
        release = workspace / "observer-release"
        try:
            async with selected_session(workspace, remote) as session:
                assert (await session.run("Start the observer")).final_output == "Process retained"
                outputs = [
                    item
                    for item in mock_model.requests[-1]["input"]
                    if item.get("type") == "function_call_output"
                ]
                if any(
                    "app-server socket directory must be a user-owned directory with mode 0700"
                    in str(item.get("output", ""))
                    for item in outputs
                ):
                    pytest.skip(
                        "Stock command sandbox requires a private app-server socket directory"
                    )
                assert (workspace / "observer-ready").is_file(), outputs
                mock_model.reply("Next turn")
                assert (await session.run("Continue")).final_output == "Next turn"
                release.write_text("Bytes released in the same executor")
                for _ in range(1000):
                    copied = workspace / "observer-copy"
                    if copied.exists() and copied.read_text() == release.read_text():
                        break
                    await asyncio.sleep(0.01)
                else:
                    pytest.fail("The retained native process did not observe its workspace")
        finally:
            # Release the command even when an assertion fails before the next turn.
            release.touch()

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
@pytest.mark.parametrize("file_count", [3, 6])
def test_directory_source_work_is_linear(mock_model, tmp_path, monkeypatch, remote, file_count):
    from types import SimpleNamespace

    from openai_agents.codex.extensions import skills as implementation

    bundles = {}
    sources = {}
    for index in range(2):
        root = tmp_path / f"private-{index}"
        root.mkdir()
        name = f"guide-{index}"
        files = {
            "SKILL.md": f"---\nname: {name}\ndescription: Reviewed guide.\n---\nGuide.\n".encode()
        }
        files.update({f"assets/{n}.bin": bytes([n]) * 64 for n in range(file_count - 1)})
        for path, data in files.items():
            target = root / path
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(data)
        source = f"team/{name}"
        sources[source] = files
        bundles[source] = SkillBundle.directory(
            root,
            name=name,
            description="Reviewed guide.",
            reviewed={path: hashlib.sha256(data).hexdigest() for path, data in files.items()},
        )
    totals = {"read_calls": 0, "read_bytes": 0, "hash_calls": 0, "hash_bytes": 0}
    read = implementation._read
    digest = hashlib.sha256

    def read_source(*args, **kwargs):
        data = read(*args, **kwargs)
        totals["read_calls"] += 1
        totals["read_bytes"] += len(data)
        return data

    def hash_source(data):
        totals["hash_calls"] += 1
        totals["hash_bytes"] += len(data)
        return digest(data)

    monkeypatch.setattr(implementation, "_read", read_source)
    monkeypatch.setattr(implementation, "hashlib", SimpleNamespace(sha256=hash_source))
    registry = SkillBundles(bundles, policy=lambda _: "allow")
    executor = tmp_path / "executor"
    executor.mkdir()
    observed = {}
    receipts = {}

    async def run():
        @function_tool
        async def observe_files() -> str:
            for source, receipt in receipts.items():
                root = executor / receipt.path
                observed[source] = {
                    path.relative_to(root).as_posix(): path.read_bytes()
                    for path in root.rglob("*")
                    if path.is_file()
                }
            return "Observed genuine files."

        async with selected_session(executor, remote, tools=[observe_files]) as session:
            for source in sources:
                receipts[source] = await registry.materialize(
                    source, session=session, owner=lambda: "tenant"
                )
            totals.update(dict.fromkeys(totals, 0))
            mock_model.call("observe_files", {})
            mock_model.reply("Selected guides.")
            assert (
                await session.run([registry.select(f"guide-{i}") for i in range(2)])
            ).final_output == "Selected guides."
            assert observed == sources
            assert all(not (executor / receipt.path).exists() for receipt in receipts.values())

    asyncio.run(asyncio.wait_for(run(), 30))
    source_bytes = sum(len(data) for files in sources.values() for data in files.values())
    print({"files": 2 * file_count, "source_bytes": source_bytes, **totals})
    # Full source validation belongs at fixed admission checkpoints, not each write.
    assert totals["read_bytes"] <= 3 * source_bytes
    assert totals["hash_bytes"] == totals["read_bytes"]
    assert totals["hash_calls"] == totals["read_calls"] <= 3 * 2 * file_count


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
@pytest.mark.parametrize("checkpoint", ["initial", "release", "inference"])
def test_directory_mutation_still_blocks_inference(
    mock_model, tmp_path, monkeypatch, remote, checkpoint
):
    from openai_agents.codex.engine import _TurnControl

    source = tmp_path / "private"
    bundle, files = reviewed_bundle(source, marker="SOURCE_INTEGRITY", directory=True)
    registry = SkillBundles({"team/guide": bundle}, policy=lambda _: "allow")
    executor = tmp_path / "executor"
    executor.mkdir()
    target = None
    full_checks = 0
    changed = False
    observed = {}
    dispatch = _TurnControl.dispatch

    def mutate(self, callbacks, reply):
        nonlocal full_checks, changed
        params = reply.get("params", {})
        if params.get("kind") == "skill_authorization":
            full = params.get("revalidateSources", True)
            full_checks += int(full)
            if target is not None:
                observed.update(
                    (p.relative_to(target).as_posix(), p.read_bytes())
                    for p in target.rglob("*")
                    if p.is_file()
                )
            at_checkpoint = (
                (checkpoint == "initial" and full and full_checks == 1)
                or (checkpoint == "release" and not full)
                or (checkpoint == "inference" and full and full_checks == 2)
            )
            if at_checkpoint and not changed:
                (source / "references/rule.txt").write_bytes(b"UNREVIEWED_REPLACEMENT")
                changed = True
        return dispatch(self, callbacks, reply)

    monkeypatch.setattr(_TurnControl, "dispatch", mutate)

    async def run():
        nonlocal target
        async with selected_session(executor, remote) as session:
            receipt = await registry.materialize(
                "team/guide", session=session, owner=lambda: "tenant"
            )
            target = executor / receipt.path
            with pytest.raises(RunError) as denied:
                await session.run(registry.select("guide"))
            assert changed
            assert denied.value.code == "skill_authorization_denied"
            assert not mock_model.requests
            assert observed == ({} if checkpoint == "initial" else files)
            assert not target.exists()
            mock_model.reply("Plain turn remains usable.")
            assert (await session.run("Continue")).final_output == "Plain turn remains usable."

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
@pytest.mark.parametrize("authority", ["owner", "policy"])
@pytest.mark.parametrize("released", [0, 1])
def test_lightweight_file_grants_remain_live(
    mock_model, tmp_path, monkeypatch, remote, authority, released
):
    from openai_agents.codex.engine import _TurnControl

    bundle, _ = reviewed_bundle(tmp_path / "private", marker="LIVE_GRANT", directory=True)
    executor = tmp_path / "executor"
    executor.mkdir()
    target = None
    principal = "tenant"
    allowed = True
    grants = 0
    observed = set()
    dispatch = _TurnControl.dispatch
    registry = SkillBundles({"team/guide": bundle}, policy=lambda _: "allow" if allowed else "deny")

    def revoke(self, callbacks, reply):
        nonlocal principal, allowed, grants
        params = reply.get("params", {})
        if params.get("kind") == "skill_authorization" and params.get("revalidateSources") is False:
            grants += 1
            if grants == released + 1:
                observed.update(
                    p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()
                )
                if authority == "owner":
                    principal = "other"
                else:
                    allowed = False
        return dispatch(self, callbacks, reply)

    monkeypatch.setattr(_TurnControl, "dispatch", revoke)

    async def run():
        nonlocal target
        async with selected_session(executor, remote) as session:
            receipt = await registry.materialize(
                "team/guide", session=session, owner=lambda: principal
            )
            target = executor / receipt.path
            with pytest.raises(RunError) as denied:
                if authority == "owner":
                    async for _ in session.stream(registry.select("guide")):
                        pass
                else:
                    await session.run(registry.select("guide"))
            assert grants == released + 1
            assert observed == (set() if released == 0 else {"SKILL.md"})
            assert denied.value.code == "skill_authorization_denied"
            assert not mock_model.requests
            assert not target.exists()
            mock_model.reply("Plain turn remains usable.")
            assert (await session.run("Continue")).final_output == "Plain turn remains usable."

    asyncio.run(asyncio.wait_for(run(), 30))


def python_skill(scripts, *, policy=lambda _: "allow"):
    from openai_agents.classic.sandbox.entries import File

    body = b"---\nname: guide\ndescription: Reviewed project guide.\n---\nRun the guide."
    files = {"SKILL.md": body, **{f"scripts/{name}": data for name, data in scripts.items()}}
    bundle = SkillBundle.inline(
        Skill(
            name="guide",
            description="Reviewed project guide.",
            content=body,
            scripts={name: File(content=data) for name, data in scripts.items()},
        ),
        reviewed={path: hashlib.sha256(data).hexdigest() for path, data in files.items()},
    )
    return SkillBundles({"team/guide": bundle}, policy=policy), files


@pytest.mark.parametrize("remote", [False, True], ids=["local", "exec-server"])
def test_python_helper_imports_clean_up_and_retry(mock_model, workspace, remote):
    registry, files = python_skill(
        {
            "main.py": b"import helper\nprint(helper.message)\n",
            "helper.py": b"from package.nested import message\n",
            "package/__init__.py": b"",
            "package/nested/__init__.py": b"message = 'imported'\n",
            "data/note.txt": b"Read only.",
        }
    )
    selected = registry.select("guide")
    outputs = []

    async def run():
        @function_tool
        async def run_example() -> str:
            # Both test executors share this host. Ignore the test runner's bytecode
            # settings so the interpreter attempts its ordinary import cache writes.
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-E",
                "-S",
                "main.py",
                cwd=staged / "scripts",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await process.communicate()
            outputs.append(
                (
                    process.returncode,
                    stdout.strip(),
                    stderr,
                    (staged / "scripts/data/__pycache__").exists(),
                )
            )
            return "Ran"

        async with selected_session(workspace, remote, tools=[run_example]) as session:
            receipt = await registry.materialize(
                selected.path, session=session, owner=lambda: "owner"
            )
            assert set(receipt.files) == set(files)
            staged = workspace / receipt.path
            for attempt in range(2):
                mock_model.call("run_example", {}, call_id=f"import-{attempt}")
                mock_model.reply("Done")
                assert (await session.run(selected)).final_output == "Done"
                assert outputs == [(0, b"imported", b"", False)] * (attempt + 1)
                assert not staged.exists()

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("declared", ["__pycache__", "__pycache__/reviewed.txt"])
def test_python_cache_path_in_the_reviewed_manifest_takes_precedence(
    mock_model, workspace, declared
):
    registry, files = python_skill({"helper.py": b"pass\n", declared: b"Reviewed data"})
    observed = {}
    mock_model.call("inspect_declared_files", {})
    mock_model.reply("Done")

    async def run():
        @function_tool
        async def inspect_declared_files() -> str:
            observed.update(
                (path.relative_to(staged).as_posix(), path.read_bytes())
                for path in staged.rglob("*")
                if path.is_file()
            )
            return "Checked"

        async with selected_session(workspace, False, tools=[inspect_declared_files]) as session:
            receipt = await registry.materialize(
                "team/guide", session=session, owner=lambda: "owner"
            )
            staged = workspace / receipt.path
            assert (await session.run(registry.select("guide"))).final_output == "Done"
            assert observed == files
            assert not staged.exists()

    asyncio.run(asyncio.wait_for(run(), 30))


def test_foreign_python_cache_contents_require_a_fresh_workspace(mock_model, workspace):
    registry, _ = python_skill({"helper.py": b"pass\n"})
    mock_model.call("replace_cache", {})
    mock_model.reply("Done")

    async def run():
        @function_tool
        async def replace_cache() -> str:
            cache.unlink(missing_ok=True)
            cache.mkdir()
            (cache / "foreign.pyc").write_bytes(b"Application data")
            return "Replaced"

        async with selected_session(workspace, False, tools=[replace_cache]) as session:
            receipt = await registry.materialize(
                "team/guide", session=session, owner=lambda: "owner"
            )
            cache = workspace / receipt.path / "scripts/__pycache__"
            with pytest.raises(RunError) as failure:
                await session.run(registry.select("guide"))
            assert failure.value.code == "skill_cleanup_failed"
            assert (cache / "foreign.pyc").read_bytes() == b"Application data"
            assert not (cache.parent / "helper.py").exists()
            with pytest.raises(EngineError, match="closed"):
                await session.run("Never reuse that workspace")

    asyncio.run(asyncio.wait_for(run(), 30))


def test_python_cache_claimed_during_approval_is_not_overwritten(mock_model, workspace):
    cache = None

    def policy(_):
        # App code can claim an undeclared path while the binding awaits approval.
        if cache is not None and cache.parent.is_dir() and not cache.exists():
            cache.write_bytes(b"Caller data")
        return "allow"

    registry, _ = python_skill({"helper.py": b"pass\n"}, policy=policy)

    async def run():
        nonlocal cache
        async with selected_session(workspace, False) as session:
            receipt = await registry.materialize(
                "team/guide", session=session, owner=lambda: "owner"
            )
            cache = workspace / receipt.path / "scripts/__pycache__"
            with pytest.raises(RunError) as failure:
                await session.run(registry.select("guide"))
            assert failure.value.code == "skill_cleanup_failed"
            assert cache.read_bytes() == b"Caller data"
            assert not mock_model.requests

    asyncio.run(asyncio.wait_for(run(), 30))
