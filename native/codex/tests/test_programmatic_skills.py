"""Check bundle sources and public Session requests with an offline transport.

The transport double controls request completion. The installed package tests
exercise filesystem checks and skill activation in the native runtime.
"""

import asyncio
import hashlib
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from traceback import TracebackException
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from openai_agents.codex import (
    Agent,
    EngineError,
    InMemorySessionStorage,
    LocalEnvironment,
    RunError,
    Sandbox,
)
from openai_agents.codex.extensions.skills import Skill, SkillBundle, SkillBundles

BODY = b"---\nname: guide\ndescription: Reviewed guide.\n---\nUse references/rule.txt"
FILES = {"SKILL.md": BODY, "references/rule.txt": b"REVIEWED RULE", "assets/data.bin": b"\x00\xff"}
DIGESTS = {name: hashlib.sha256(data).hexdigest() for name, data in FILES.items()}


def inline():
    from openai_agents.classic.sandbox.entries import File

    return SkillBundle.inline(
        Skill(
            name="guide",
            description="Guide",
            content=BODY,
            references={"rule.txt": File(content=FILES["references/rule.txt"])},
            assets={"data.bin": File(content=FILES["assets/data.bin"])},
        ),
        reviewed=DIGESTS,
        dependencies=("admin/required-tool",),
    )


class Peer:
    def __init__(self):
        self.requests = []
        self.replies = asyncio.Queue()
        self.entered = asyncio.Event()
        self.release = None
        self.error = False
        self.closed = False

    def send(self, message):
        request = json.loads(message)
        self.requests.append(request)
        result = {"thread_id": "synthetic"} if request["method"] == "open" else None
        if request["method"] == "prepare":
            result = {"thread_id": "synthetic", "version": 1, "items": []}
        if request["method"] == "run":
            self.replies.put_nowait(
                json.dumps({"method": "turn/started", "params": {"turn_id": "turn-synthetic"}})
            )
            result = {
                "turn_id": "turn-synthetic",
                "final_output": "Unchanged string turn",
                "state": {"thread_id": "synthetic", "version": 1, "items": []},
                "thread_usage": None,
                "model_context_window": None,
            }
        reply = {"id": request["id"], "result": result}
        if self.error and request["method"] == "materialize_skill":
            reply = {"id": request["id"], "error": {"message": "Synthetic copy failure"}}
        self.replies.put_nowait(json.dumps(reply))

    async def receive(self):
        if self.requests[-1]["method"] == "materialize_skill":
            self.entered.set()
            if self.release is not None:
                await self.release.wait()
        return await self.replies.get()

    async def close(self):
        self.closed = True


def transport(peer):
    return patch.multiple(
        "openai_agents.codex.engine",
        _native=lambda: SimpleNamespace(Engine=lambda _: peer, codex_version="0.172.0"),
        import_module=lambda _: SimpleNamespace(bundled_codex_path=lambda: Path("/unused/codex")),
    )


def test_prompt_during_provisioning_cannot_dispatch_after_interrupt(tmp_path):
    peer = Peer()
    peer.release = asyncio.Event()
    registry = SkillBundles({"admin/guide": inline()}, policy=lambda _: "allow")

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                staging = asyncio.create_task(
                    registry.materialize("admin/guide", session=session, owner=lambda: "tenant")
                )
                await peer.entered.wait()
                attempted = asyncio.create_task(session.run("Must not reach the model"))
                # A ready-queue barrier lets the prompt reach lifecycle admission without sleeps.
                reached = asyncio.Event()
                asyncio.get_running_loop().call_soon(reached.set)
                await reached.wait()
                await session.interrupt()
                peer.release.set()
                await staging
                with pytest.raises(EngineError):
                    await attempted
                assert not any(request.get("method") == "run" for request in peer.requests)
                assert not peer.closed
                result = await session.run("The following prompt succeeds")
                assert result.final_output == "Unchanged string turn"

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("failure", ["revoked", "unstaged", "unissued", "changed", "removed"])
def test_local_selection_preparation_failure_preserves_next_turn(tmp_path, failure):
    from openai_agents.codex.extensions.skills import SkillInput

    source = tmp_path / "source"
    for name, data in FILES.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    access = ["allow"]
    registry = SkillBundles(
        {
            "admin/guide": SkillBundle.directory(
                source, name="guide", description="Guide", reviewed=DIGESTS
            )
        },
        policy=lambda _: access[0],
    )
    selected = registry.select("guide")
    peer = Peer()
    storage = ReplacingStorage()

    async def run():
        nonlocal selected
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path), storage=storage
            ) as session:
                if failure != "unstaged":
                    await registry.materialize(
                        selected.path, session=session, owner=lambda: "tenant"
                    )
                if failure == "revoked":
                    access[0] = "deny"
                elif failure == "unissued":
                    selected = SkillInput(selected.name, selected.path, registry)
                elif failure == "changed":
                    (source / "SKILL.md").write_bytes(b"Changed reviewed source")
                elif failure == "removed":
                    (source / "SKILL.md").unlink()
                snapshot = session.snapshot()
                committed = storage.commits
                with pytest.raises((PermissionError, ValueError, OSError)):
                    await session.run(selected)
                assert storage.commits == committed
                assert storage.rollbacks == 1
                assert session.snapshot() == snapshot
                assert not any(request.get("method") == "run" for request in peer.requests)
                assert not peer.closed
                result = await session.run("The following prompt succeeds")
                assert result.final_output == "Unchanged string turn"
                assert session.snapshot() == storage._states[session.id]

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("directory", [False, True])
def test_lazy_selected_executor_contains_exact_supporting_files(tmp_path, directory):
    root = tmp_path / "source"
    if directory:
        for name, data in FILES.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (root / "unreviewed").write_text("DO NOT COPY")
        bundle = SkillBundle.directory(root, name="guide", description="Guide", reviewed=DIGESTS)
    else:
        bundle = inline()
    registry = SkillBundles({"admin/guide": bundle}, policy=lambda _: "allow")
    assert registry.discover() == [{"source": "admin/guide", "description": "Guide"}]
    peer = Peer()
    remote = Sandbox(
        id="selected", url="wss://executor.invalid", cwd="/executor-only/work", token="synthetic"
    )

    async def run():
        with transport(peer):
            async with Agent(model="test").session(environment=remote) as session:
                receipt = await registry.materialize(
                    "admin/guide", session=session, owner=lambda: "tenant"
                )
                assert receipt.source == "admin/guide" and set(receipt.files) == set(FILES)
                assert receipt.path.startswith(".sdk_skill_")

    asyncio.run(run())
    assert peer.requests[0]["params"]["sandbox"] == remote._params()
    copy = next(r["params"] for r in peer.requests if r["method"] == "materialize_skill")
    assert {name: bytes(data) for name, data in copy["files"].items()} == FILES
    assert not Path("/executor-only/work").exists()
    assert not list(tmp_path.glob(".sdk_skill_*"))
    assert not any(r["method"] == "run" for r in peer.requests)


def test_same_names_require_path_and_unstaged_selection_fails_closed(tmp_path):
    registry = SkillBundles(
        {"admin/guide": inline(), "plugin/guide": inline()}, policy=lambda _: "allow"
    )
    with pytest.raises(ValueError, match="exact"):
        registry.select("guide")
    selected = registry.select("guide", path="plugin/guide")
    assert selected.name == "guide" and selected.path == "plugin/guide"
    peer = Peer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                with pytest.raises(PermissionError, match="Materialize"):
                    await session.run(selected)
                assert not peer.closed
                await session.run("The following prompt succeeds")

    asyncio.run(run())
    assert [r["method"] for r in peer.requests] == ["open", "run", "close"]
    assert peer.closed


@pytest.mark.parametrize("access", ["describe", "deny"])
def test_policy_never_turns_discovery_into_a_grant(tmp_path, access):
    missing = SkillBundle.directory(
        tmp_path / "missing", name="guide", description="Guide", reviewed=DIGESTS
    )
    registry = SkillBundles({"legacy/guide": missing}, policy=lambda _: access)
    assert registry.discover() == (
        [] if access == "deny" else [{"source": "legacy/guide", "description": "Guide"}]
    )
    with pytest.raises(ValueError):
        registry.select("guide", path="legacy/guide")
    peer = Peer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                with pytest.raises(PermissionError):
                    await registry.materialize(
                        "legacy/guide", session=session, owner=lambda: "tenant"
                    )

    asyncio.run(run())
    assert not any(r["method"] == "materialize_skill" for r in peer.requests)


@pytest.mark.parametrize("fault", ["missing", "changed", "symlink", "hardlink", "directory"])
def test_unsafe_lazy_sources_fail_before_any_executor_write(tmp_path, fault):
    root = tmp_path / "source"
    root.mkdir()
    file = root / "SKILL.md"
    if fault == "directory":
        file.mkdir()
    elif fault != "missing":
        file.write_bytes(BODY if fault != "changed" else b"CHANGED")
    if fault == "symlink":
        file.rename(root / "target")
        file.symlink_to(root / "target")
    if fault == "hardlink":
        os.link(file, root / "alias")
    bundle = SkillBundle.directory(
        root, name="guide", description="Guide", reviewed={"SKILL.md": DIGESTS["SKILL.md"]}
    )
    registry = SkillBundles({"admin/guide": bundle}, policy=lambda _: "allow")
    peer = Peer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                for _ in range(3 if fault == "directory" else 1):
                    with pytest.raises((OSError, ValueError)):
                        await registry.materialize(
                            "admin/guide", session=session, owner=lambda: "tenant"
                        )

    asyncio.run(run())
    descriptors = Path("/proc/self/fd")
    if fault == "directory" and descriptors.exists():
        assert not any(fd.resolve() == file for fd in descriptors.iterdir())
    assert not any(r["method"] == "materialize_skill" for r in peer.requests)


def test_repeated_staging_cancellation_waits_for_executor_cleanup(tmp_path):
    # Native close joins the worker that owns in-flight writes and temporary files.
    # The barrier lets a second cancellation race that join deterministically.
    async def run():
        closing = asyncio.Event()
        release = asyncio.Event()

        class DelayedClose(Peer):
            async def close(self):
                closing.set()
                await release.wait()
                await super().close()

        peer = DelayedClose()
        peer.release = asyncio.Event()
        registry = SkillBundles({"team/guide": inline()}, policy=lambda _: "allow")
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                pending = asyncio.create_task(
                    registry.materialize("team/guide", session=session, owner=lambda: "tenant")
                )
                try:
                    await peer.entered.wait()
                    pending.cancel()
                    await closing.wait()
                    pending.cancel()
                    reached = asyncio.Event()
                    asyncio.get_running_loop().call_soon(reached.set)
                    await reached.wait()
                    assert not pending.done()
                finally:
                    release.set()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                assert peer.closed
                with pytest.raises(EngineError, match="closed"):
                    await session.run("Do not reuse a cancelled session")

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("fault", ["revoked", "cancelled", "copy"])
@pytest.mark.parametrize("directory", [False, True])
def test_in_flight_failure_never_publishes_receipt_or_reuses_session(tmp_path, fault, directory):
    peer = Peer()
    entitled = True
    files = {
        "SKILL.md": BODY + b" STAGING_PRIVATE_BODY",
        "references/rule.txt": b"STAGING_PRIVATE_REFERENCE",
    }
    bundle = reviewed_files(tmp_path, files, directory)
    registry = SkillBundles(
        {"admin/guide": bundle}, policy=lambda _: "allow" if entitled else "deny"
    )

    async def run():
        nonlocal entitled
        peer.release = asyncio.Event()
        peer.error = fault == "copy"
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                task = asyncio.create_task(
                    registry.materialize("admin/guide", session=session, owner=lambda: "tenant")
                )
                await peer.entered.wait()
                if fault == "cancelled":
                    task.cancel()
                    expected = asyncio.CancelledError
                else:
                    entitled = fault != "revoked"
                    peer.release.set()
                    expected = PermissionError if fault == "revoked" else RunError
                with pytest.raises(expected) as caught:
                    await task
                assert_no_payload_in_sdk_frames(caught.value, "STAGING_PRIVATE_BODY")
                assert_no_payload_in_sdk_frames(caught.value, "STAGING_PRIVATE_REFERENCE")
                with pytest.raises(EngineError):
                    session._check_skill_workspace()
        assert peer.closed

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("directory", [False, True])
@pytest.mark.parametrize("fault", ["after_digest", "before_copy"])
def test_prepublication_failures_keep_selected_executor_payload_private(tmp_path, directory, fault):
    copy_failure = OSError("Synthetic executor pre-copy failure")
    copy_cause = RuntimeError("Synthetic transport cause")

    class FailedSend(Peer):
        def send(self, message):
            if fault == "before_copy" and json.loads(message)["method"] == "materialize_skill":
                raise copy_failure from copy_cause
            super().send(message)

    peer = FailedSend()
    calls = 0

    def policy(_):
        nonlocal calls
        calls += 1
        return "deny" if fault == "after_digest" and calls == 2 else "allow"

    files = {
        "SKILL.md": BODY + b" STAGING_PRIVATE_BODY",
        "references/rule.txt": b"STAGING_PRIVATE_REFERENCE",
    }
    registry = SkillBundles(
        {"admin/guide": reviewed_files(tmp_path, files, directory)}, policy=policy
    )
    remote = Sandbox(id="selected", url="wss://executor.invalid", cwd="/work", token="synthetic")

    async def run():
        with transport(peer):
            async with Agent(model="test").session(environment=remote) as session:
                expected = PermissionError if fault == "after_digest" else OSError
                with pytest.raises(expected) as caught:
                    await registry.materialize(
                        "admin/guide", session=session, owner=lambda: "tenant"
                    )
                assert type(caught.value) is expected
                assert_no_payload_in_sdk_frames(caught.value, "STAGING_PRIVATE_BODY")
                assert_no_payload_in_sdk_frames(caught.value, "STAGING_PRIVATE_REFERENCE")
                assert not session._skill_bindings
                assert not any(r["method"] == "materialize_skill" for r in peer.requests)
                if fault == "after_digest":
                    assert calls == 2
                    await session.run("A denied publication leaves the session usable")
                else:
                    assert caught.value is copy_failure
                    assert caught.value.__cause__ is copy_cause
                    captured = TracebackException.from_exception(caught.value, capture_locals=True)
                    app_frames = [frame for frame in captured.stack if frame.name == "send"]
                    assert any("message" in frame.locals for frame in app_frames)
                    assert peer.closed

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("directory", [False, True])
def test_rejected_manifest_is_private_in_both_public_constructors(tmp_path, directory):
    reviewed = {"SKILL.md": "INVALID_PRIVATE_DIGEST"}
    with pytest.raises(ValueError, match="reviewed bundle manifest") as caught:
        if directory:
            SkillBundle.directory(tmp_path, name="guide", description="Guide", reviewed=reviewed)
        else:
            SkillBundle.inline(
                Skill(name="guide", description="Guide", content=BODY), reviewed=reviewed
            )
    assert_no_payload_in_sdk_frames(caught.value, "INVALID_PRIVATE_DIGEST")
    assert reviewed["SKILL.md"] == "INVALID_PRIVATE_DIGEST"


def test_absent_executor_cannot_read_a_source(tmp_path):
    missing = SkillBundle.directory(
        tmp_path / "missing", name="guide", description="Guide", reviewed=DIGESTS
    )
    registry = SkillBundles({"admin/guide": missing}, policy=lambda _: "allow")
    peer = Peer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(environment=None) as session:
                with pytest.raises(EngineError, match="executor"):
                    await registry.materialize(
                        "admin/guide", session=session, owner=lambda: "tenant"
                    )

    asyncio.run(run())
    assert not any(r["method"] == "materialize_skill" for r in peer.requests)


@pytest.mark.parametrize(
    "name", ["../escape", "scripts/../escape", "scripts\\escape", "scripts/A/", "other/file"]
)
def test_bundle_rejects_unsafe_manifest_paths(tmp_path, name):
    with pytest.raises(ValueError):
        SkillBundle.directory(
            tmp_path,
            name="guide",
            description="Guide",
            reviewed={"SKILL.md": DIGESTS["SKILL.md"], name: "0" * 64},
        )


def test_registry_copies_inline_artifacts_and_does_not_resolve_dependencies(tmp_path):
    from openai_agents.classic.sandbox.entries import File

    original = Skill(name="guide", description="Guide", content=BODY)
    bundle = SkillBundle.inline(
        original,
        reviewed={"SKILL.md": DIGESTS["SKILL.md"]},
        dependencies=("plugin://descriptive-only",),
    )
    registry = SkillBundles({"legacy/guide": bundle}, policy=lambda _: "hidden")
    original.content = "MUTATED"
    bundle._inline.content = File(content=b"MUTATED CALLER COPY")
    assert registry.discover() == []
    selected = registry.select("guide", path="legacy/guide")
    assert selected.path == "legacy/guide"
    peer = Peer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                receipt = await registry.materialize(
                    selected.path, session=session, owner=lambda: "tenant"
                )
                assert receipt.dependencies == ("plugin://descriptive-only",)

    asyncio.run(run())
    copies = [request for request in peer.requests if request["method"] == "materialize_skill"]
    assert len(copies) == 1 and bytes(copies[0]["params"]["files"]["SKILL.md"]) == BODY
    assert all("plugin://" not in json.dumps(request) for request in peer.requests)


def test_revocation_during_source_validation_prevents_dispatch(tmp_path):
    registry = SkillBundles(
        {"admin/guide": inline()}, policy=lambda _: "allow" if entitled else "deny"
    )
    entitled = True
    peer = Peer()
    load = SkillBundle._load

    def revoke(bundle):
        nonlocal entitled
        result = load(bundle)
        entitled = False
        return result

    async def run():
        with transport(peer), patch.object(SkillBundle, "_load", revoke):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                with pytest.raises(PermissionError):
                    await registry.materialize(
                        "admin/guide", session=session, owner=lambda: "tenant"
                    )

    asyncio.run(run())
    assert not any(request["method"] == "materialize_skill" for request in peer.requests)


def test_manifest_limits_and_inline_permissions_are_checked(tmp_path):
    from openai_agents.classic.sandbox.entries import File, LocalFile
    from openai_agents.classic.sandbox.types import Permissions

    with pytest.raises(ValueError, match="bounded"):
        SkillBundle.directory(
            tmp_path,
            name="guide",
            description="Guide",
            reviewed={"SKILL.md": "0" * 64, **{f"references/{i}": "0" * 64 for i in range(64)}},
        )
    for entry in (
        LocalFile(src=tmp_path / "host"),
        File(content=BODY, permissions=Permissions(owner=0o47)),
    ):
        with pytest.raises(ValueError):
            SkillBundle.inline(
                Skill(name="guide", description="Guide", content=entry),
                reviewed={"SKILL.md": DIGESTS["SKILL.md"]},
            )
    with pytest.raises(ValueError, match="size"):
        content = b"a" * (2 * 1024 * 1024 + 1)
        SkillBundle.inline(
            Skill(name="guide", description="Guide", content=content),
            reviewed={"SKILL.md": hashlib.sha256(content).hexdigest()},
        )


@pytest.mark.parametrize("restricted_file", ["SKILL.md", "references/rule.txt"])
def test_owner_only_file_is_rejected_before_copy_under_standard_umask(tmp_path, restricted_file):
    from openai_agents.classic.sandbox.entries import File
    from openai_agents.classic.sandbox.types import Permissions

    peer = Peer()
    tmp_path.chmod(0o755)

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                entries = {name: File(content=data) for name, data in FILES.items()}
                entries[restricted_file] = File(
                    content=FILES[restricted_file],
                    permissions=Permissions(owner=4, group=0, other=0),
                )
                with pytest.raises(ValueError, match="permissions"):
                    bundle = SkillBundle.inline(
                        Skill(
                            name="guide",
                            description="Guide",
                            content=entries["SKILL.md"],
                            references={"rule.txt": entries["references/rule.txt"]},
                            assets={"data.bin": entries["assets/data.bin"]},
                        ),
                        reviewed=DIGESTS,
                    )
                    await SkillBundles(
                        {"admin/guide": bundle}, policy=lambda _: "allow"
                    ).materialize("admin/guide", session=session, owner=lambda: "tenant")
                assert not any(r["method"] == "materialize_skill" for r in peer.requests)
                assert not list(tmp_path.glob(".sdk_skill_*"))
                await SkillBundles({"admin/guide": inline()}, policy=lambda _: "allow").materialize(
                    "admin/guide", session=session, owner=lambda: "tenant"
                )
                await session.run("Default permissions remain supported")

    previous = os.umask(0o022)
    try:
        asyncio.run(asyncio.wait_for(run(), 5))
    finally:
        os.umask(previous)


def reviewed_files(tmp_path, files, directory):
    from openai_agents.classic.sandbox.entries import File

    digests = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    if directory:
        source = tmp_path / "source"
        for name, data in files.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return SkillBundle.directory(source, name="guide", description="Guide", reviewed=digests)
    return SkillBundle.inline(
        Skill(
            name="guide",
            description="Guide",
            content=files["SKILL.md"],
            references={
                name.removeprefix("references/"): File(content=data)
                for name, data in files.items()
                if name.startswith("references/")
            },
        ),
        reviewed=digests,
    )


def assert_no_payload_in_sdk_frames(error, marker):
    import openai_agents

    package = Path(openai_agents.__file__).resolve().parent
    captured = TracebackException.from_exception(error, capture_locals=True)
    frames = [
        frame for frame in captured.stack if Path(frame.filename).resolve().is_relative_to(package)
    ]
    assert frames
    for frame in frames:
        assert marker not in repr(frame.locals), (frame.name, frame.locals)
        wire_marker = ", ".join(str(byte) for byte in marker.encode())
        assert wire_marker not in repr(frame.locals), (frame.name, frame.locals)


@pytest.mark.parametrize("directory", [False, True])
@pytest.mark.parametrize("invalid_file", ["SKILL.md", "references/rule.txt"])
def test_rejected_utf8_never_survives_in_public_exception(tmp_path, directory, invalid_file):
    private = b"REJECTED_PRIVATE_SKILL_PAYLOAD_\xff_END"
    files = {"SKILL.md": BODY, "references/rule.txt": b"Valid reference"}
    files[invalid_file] = private
    peer = Peer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                with pytest.raises(ValueError) as caught:
                    bundle = reviewed_files(tmp_path, files, directory)
                    await SkillBundles(
                        {"admin/guide": bundle}, policy=lambda _: "allow"
                    ).materialize("admin/guide", session=session, owner=lambda: "tenant")
                error = caught.value
                assert type(error) is ValueError
                assert error.args == ("Skill text must be UTF-8",)
                assert error.__cause__ is None and error.__context__ is None
                assert not hasattr(error, "object")
                assert "REJECTED_PRIVATE" not in repr(error)
                assert "REJECTED_PRIVATE" not in repr(error.args)
                assert_no_payload_in_sdk_frames(error, "REJECTED_PRIVATE")
                assert files[invalid_file] == private
                assert not any(r["method"] == "materialize_skill" for r in peer.requests)
                await session.run("The following plain prompt succeeds")

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("operation", ["materialize", "dispatch"])
def test_changed_directory_payload_is_absent_from_sdk_failure_frames(tmp_path, operation):
    peer = Peer()
    files = {"SKILL.md": BODY, "references/rule.txt": b"Reviewed reference"}
    bundle = reviewed_files(tmp_path, files, directory=True)
    registry = SkillBundles({"admin/guide": bundle}, policy=lambda _: "allow")
    selected = registry.select("guide")
    private = b"UNREVIEWED_REPLACEMENT_PAYLOAD"

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                if operation == "dispatch":
                    await registry.materialize(
                        selected.path, session=session, owner=lambda: "tenant"
                    )
                (tmp_path / "source/references/rule.txt").write_bytes(private)
                with pytest.raises(ValueError, match="reviewed digest changed") as caught:
                    if operation == "dispatch":
                        await session.run(selected)
                    else:
                        await registry.materialize(
                            selected.path, session=session, owner=lambda: "tenant"
                        )
                assert_no_payload_in_sdk_frames(caught.value, "UNREVIEWED_REPLACEMENT")
                assert not any(r["method"] == "run" for r in peer.requests)
                await session.run("A source refusal leaves the session usable")

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("directory", [False, True])
@pytest.mark.parametrize(
    "case",
    ["multibyte_at_limit", "multibyte_over_limit", "directive_after_cutoff", "supporting_budget"],
)
def test_main_prompt_limit_preserves_required_bytes_and_supporting_budget(
    tmp_path, directory, case
):
    remaining = 8000 - len(BODY)
    main = BODY + b" " * (remaining % 2) + "é".encode() * (remaining // 2)
    assert len(main) == 8000
    if case == "multibyte_over_limit":
        main += "é".encode()
    elif case == "directive_after_cutoff":
        main = b" " * 8000 + b"Required directive after the stock prompt cutoff"
    reference = "Long valid supporting material. é\n".encode() * 1000
    assert len(reference) > 8000
    if case == "supporting_budget":
        reference = b"a" * (2 * 1024 * 1024)
    files = {"SKILL.md": main, "references/rule.txt": reference}
    peer = Peer()

    async def materialize(session):
        bundle = reviewed_files(tmp_path, files, directory)
        return await SkillBundles({"admin/guide": bundle}, policy=lambda _: "allow").materialize(
            "admin/guide", session=session, owner=lambda: "tenant"
        )

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                if case == "multibyte_at_limit":
                    await materialize(session)
                    copied = next(
                        r["params"]["files"]
                        for r in peer.requests
                        if r["method"] == "materialize_skill"
                    )
                    assert bytes(copied["SKILL.md"]) == main
                    assert bytes(copied["references/rule.txt"]) == reference
                else:
                    message = (
                        "size|budget"
                        if case == "supporting_budget"
                        else "8,000 UTF-8 bytes.*references"
                    )
                    with pytest.raises(ValueError, match=message):
                        await materialize(session)
                    assert not any(r["method"] == "materialize_skill" for r in peer.requests)
                await session.run("The following plain prompt succeeds")

    asyncio.run(asyncio.wait_for(run(), 5))


def test_staging_and_close_keep_one_native_reader(tmp_path):
    peer = Peer()
    registry = SkillBundles({"admin/guide": inline()}, policy=lambda _: "allow")

    async def run():
        peer.release = asyncio.Event()
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                copy = asyncio.create_task(
                    registry.materialize("admin/guide", session=session, owner=lambda: "tenant")
                )
                await peer.entered.wait()
                closing = asyncio.create_task(session.close())
                try:
                    # Closing marks the session before it can acquire the copy's lock.
                    assert not any(request["method"] == "close" for request in peer.requests)
                finally:
                    peer.release.set()
                await copy
                await closing
        assert [request["method"] for request in peer.requests] == [
            "open",
            "materialize_skill",
            "close",
        ]
        assert peer.closed

    asyncio.run(asyncio.wait_for(run(), 5))


def test_existing_dollar_invocation_is_unchanged_and_active_turn_cannot_stage(tmp_path):
    registry = SkillBundles(
        {
            "admin/guide": SkillBundle.directory(
                tmp_path / "missing", name="guide", description="Guide", reviewed=DIGESTS
            )
        },
        policy=lambda _: "allow",
    )
    peer = Peer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                events = session.stream("Use $existing-guide")
                try:
                    started = await anext(events)
                    assert started.turn_id == "turn-synthetic"
                    with pytest.raises(EngineError, match="idle"):
                        await registry.materialize(
                            "admin/guide", session=session, owner=lambda: "tenant"
                        )
                    result = await anext(events)
                    assert result.final_output == "Unchanged string turn"
                finally:
                    await events.aclose()

    asyncio.run(asyncio.wait_for(run(), 5))
    turns = [request for request in peer.requests if request["method"] == "run"]
    assert len(turns) == 1 and turns[0]["params"] == {"text": "Use $existing-guide"}
    assert not any(request["method"] == "materialize_skill" for request in peer.requests)


@pytest.mark.parametrize("change", ["none", "policy", "owner", "forged", "foreign_session"])
def test_typed_selection_dispatch_checks_live_scope(tmp_path, change):
    from dataclasses import replace

    access = ["allow"]
    owner = ["tenant"]
    registry = SkillBundles({"admin/guide": inline()}, policy=lambda _: access[0])
    selected = registry.select("guide", path="admin/guide")
    peer = Peer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                receipt = await registry.materialize(
                    selected.path, session=session, owner=lambda: owner[0]
                )
                if change == "policy":
                    access[0] = "deny"
                elif change == "owner":
                    owner[0] = "other"
                selection = replace(selected) if change == "forged" else selected
                if change == "none":
                    await session.run(["Apply this exact skill", selection])
                    staged = next(
                        r["params"] for r in peer.requests if r["method"] == "materialize_skill"
                    )
                    dispatched = next(r["params"] for r in peer.requests if r["method"] == "run")
                    assert dispatched == {
                        "input": [
                            {"type": "text", "text": "Apply this exact skill"},
                            {
                                "type": "skill",
                                "name": "guide",
                                "directory": receipt.path,
                                "owner": staged["owner"],
                            },
                        ]
                    }
                    assert "tenant" not in staged["owner"] and len(staged["owner"]) == 64
                    assert BODY.decode() not in json.dumps(dispatched)
                elif change == "foreign_session":
                    # Even a live registry/selector cannot transfer an executor grant.
                    async with Agent(model="test").session(
                        environment=LocalEnvironment(workspace_directory=tmp_path)
                    ) as other:
                        with pytest.raises(PermissionError):
                            await other.run(selection)
                else:
                    with pytest.raises(PermissionError):
                        await session.run(selection)
                if change != "none":
                    assert not any(r["method"] == "run" for r in peer.requests)

    asyncio.run(run())


def test_lazy_source_is_revalidated_before_typed_dispatch(tmp_path):
    for name, content in FILES.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    registry = SkillBundles(
        {
            "admin/guide": SkillBundle.directory(
                tmp_path,
                name="guide",
                description="Guide",
                reviewed=DIGESTS,
            )
        },
        policy=lambda _: "allow",
    )
    selected = registry.select("guide", path="admin/guide")
    peer = Peer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                await registry.materialize(selected.path, session=session, owner=lambda: "tenant")
                (tmp_path / "references/rule.txt").write_bytes(b"CHANGED")
                with pytest.raises(ValueError, match="review"):
                    await session.run(selected)
                assert not any(r["method"] == "run" for r in peer.requests)

    asyncio.run(run())


def test_typed_dispatch_rechecks_owner_after_async_source_validation(tmp_path):
    from openai_agents.codex._threads import run_sync

    owner = ["tenant"]
    registry = SkillBundles({"admin/guide": inline()}, policy=lambda _: "allow")
    selected = registry.select("guide", path="admin/guide")
    peer = Peer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                await registry.materialize(selected.path, session=session, owner=lambda: owner[0])

                async def validate_then_revoke(function, **kwargs):
                    # Control the async source-read boundary without starting a model turn.
                    result = await run_sync(function, **kwargs)
                    owner[0] = "other"
                    return result

                with patch("openai_agents.codex._threads.run_sync", validate_then_revoke):
                    with pytest.raises(PermissionError):
                        await session.run(selected)
                assert not any(request["method"] == "run" for request in peer.requests)

    asyncio.run(run())


class AdmissionPeer(Peer):
    """Control executor-verification completion at the existing host-callback boundary.

    A scripted model cannot suspend the native filesystem read before inference.
    This transport double tests the public Session's real callback dispatcher;
    native phase tests separately cover response identity and interruption.
    """

    def __init__(self):
        super().__init__()
        self.verifying = asyncio.Event()
        self.verified = asyncio.Event()
        self.verification = None
        self.pending_run = None
        self.model_requests = 0
        self.rejection_code = None

    def deny(self, code="skill_authorization_denied"):
        request = self.pending_run
        self.pending_run = None
        self.replies.put_nowait(
            json.dumps(
                {
                    "id": request["id"],
                    "error": {
                        "message": "Skill admission was not authorized",
                        "data": code,
                    },
                }
            )
        )

    def send(self, message):
        request = json.loads(message)
        method = request.get("method")
        if method == "run" and "input" in request["params"]:
            self.requests.append(request)
            self.pending_run = request

            async def verify():
                self.verifying.set()
                await self.verified.wait()
                if self.rejection_code is not None:
                    self.deny(self.rejection_code)
                    return
                self.replies.put_nowait(
                    json.dumps(
                        {
                            "method": "callback/request",
                            "id": f"{request['id']}:skills",
                            "params": {"kind": "skill_authorization"},
                        }
                    )
                )

            self.verification = asyncio.create_task(verify())
        elif method == "interrupt" and self.pending_run is not None:
            self.verification.cancel()
            self.deny()
        elif method is None and self.pending_run is not None:
            assert request["id"] == f"{self.pending_run['id']}:skills"
            if request.get("result") is True:
                pending = self.pending_run
                self.pending_run = None
                self.model_requests += 1
                super().send(json.dumps(pending))
            else:
                self.deny()
        else:
            if method == "run":
                self.model_requests += 1
            super().send(message)

    async def close(self):
        if self.verification is not None:
            self.verification.cancel()
            await asyncio.gather(self.verification, return_exceptions=True)
        await super().close()


class ReplacingStorage(InMemorySessionStorage):
    """Model a backend that replaces its opaque checkpoint on every successful commit."""

    def __init__(self):
        super().__init__()
        self.commits = 0
        self.rollbacks = 0
        self.failure = None

    @asynccontextmanager
    async def lock(self, session_id):
        if self.failure == "acquire":
            raise OSError("Synthetic storage acquisition failure")
        async with super().lock(session_id) as record:
            try:
                yield record
            except BaseException:
                self.rollbacks += 1
                if self.failure == "rollback":
                    raise OSError("Synthetic storage rollback failure") from None
                raise
            if self.failure == "commit":
                raise OSError("Synthetic storage commit failure")
            if record.state is not None:
                self.commits += 1
                record.state = {**record.state, "storage_revision": self.commits}


@pytest.mark.parametrize("rollback", ["success", "lost_lease", "failed_unlock"])
@pytest.mark.parametrize("api", ["run", "stream"])
def test_redis_refusal_preserves_cleanup_failure_and_successful_reuse(tmp_path, rollback, api):
    from unittest.mock import AsyncMock, MagicMock

    pytest.importorskip("redis", minversion="7")
    from redis.asyncio import Redis
    from redis.asyncio.client import Pipeline
    from redis.asyncio.retry import Retry
    from redis.backoff import NoBackoff
    from redis.exceptions import WatchError

    from openai_agents.codex.extensions.redis import RedisSessionStorage

    peer = Peer()
    allowed = [True]
    registry = SkillBundles(
        {"admin/guide": inline()}, policy=lambda _: "allow" if allowed[0] else "deny"
    )
    selected = registry.select("guide")
    committed = [None]
    pipelines = []
    readers = []

    def pipeline(*, transaction):
        # Control Redis I/O only; the actual storage owns transactions and exception chaining.
        assert transaction is True
        index = len(pipelines)
        acquiring = index % 2 == 0
        pipe = MagicMock(spec=Pipeline)
        pipelines.append(pipe)
        pipe.__aenter__.return_value = pipe
        pipe.watch = AsyncMock()
        pipe.hgetall = AsyncMock(
            return_value={} if committed[0] is None else {"snapshot": committed[0]}
        )
        pipe.hget = AsyncMock(return_value="synthetic-owner")
        lease = None if acquiring else "synthetic-owner"
        if index == 3 and rollback == "lost_lease":
            lease = None

        async def get_lease(_key):
            if index == 3:
                readers.append(asyncio.current_task())
            return lease

        pipe.get = AsyncMock(side_effect=get_lease)

        async def execute():
            if index == 3 and rollback == "failed_unlock":
                raise WatchError("Synthetic unlock transaction lost")
            if not acquiring and pipe.hset.call_args is not None:
                committed[0] = pipe.hset.call_args.kwargs["mapping"]["snapshot"]
            return []

        pipe.execute = AsyncMock(side_effect=execute)
        return pipe

    async def run():
        client = Redis(retry=Retry(NoBackoff(), 0))
        storage = RedisSessionStorage(client, lease_ttl_ms=60_000)
        try:
            with (
                transport(peer),
                patch.object(client, "pipeline", side_effect=pipeline),
                patch.object(client, "execute_command", side_effect=AssertionError("No Redis I/O")),
                patch(
                    "openai_agents.codex.extensions.redis.secrets.token_hex",
                    return_value="synthetic-owner",
                ),
            ):
                async with Agent(model="test").session(
                    environment=LocalEnvironment(workspace_directory=tmp_path), storage=storage
                ) as session:
                    await registry.materialize(
                        selected.path, session=session, owner=lambda: "tenant"
                    )
                    snapshot = session.snapshot()
                    saved = committed[0]
                    allowed[0] = False
                    with pytest.raises(
                        PermissionError if rollback == "success" else RunError
                    ) as caught:
                        if api == "run":
                            await session.run(selected)
                        else:
                            async for _ in session.stream(selected):
                                pass
                    error = caught.value
                    assert readers[0].result() is (None if rollback == "success" else error)
                    assert len(pipelines) == 4
                    assert committed[0] == saved
                    assert session.snapshot() == snapshot
                    assert not any(r["method"] == "run" for r in peer.requests)
                    assert not pipelines[3].hset.called
                    if rollback == "success":
                        assert type(error) is PermissionError
                        assert not peer.closed
                        result = await session.run("The following plain prompt succeeds")
                        assert result.final_output == "Unchanged string turn"
                        assert len(pipelines) == 6
                    else:
                        assert type(error) is RunError
                        assert type(error.__context__) is PermissionError
                        assert error.code == (
                            "conversation_owner_lost"
                            if rollback == "lost_lease"
                            else "conversation_commit_failed"
                        )
                        if rollback == "failed_unlock":
                            assert isinstance(error.__cause__, WatchError)
                        assert peer.closed
                        with pytest.raises(EngineError, match="closed"):
                            await session.run("A failed rollback forbids reuse")
        finally:
            await client.aclose()

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("denial", ["revoked", "interrupt", "unavailable"])
def test_denied_admission_rolls_back_before_next_turn_with_replacing_store(tmp_path, denial):
    peer = AdmissionPeer()
    storage = ReplacingStorage()
    access = ["allow"]
    registry = SkillBundles({"admin/guide": inline()}, policy=lambda _: access[0])
    selected = registry.select("guide")

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path), storage=storage
            ) as session:
                await registry.materialize(selected.path, session=session, owner=lambda: "tenant")
                snapshot = session.snapshot()
                committed = storage.commits
                attempted = asyncio.create_task(session.run(selected))
                await peer.verifying.wait()
                if denial == "interrupt":
                    await session.interrupt()
                else:
                    if denial == "revoked":
                        access[0] = "deny"
                    else:
                        peer.rejection_code = "skill_unavailable"
                    peer.verified.set()
                with pytest.raises(RunError) as denied:
                    await attempted
                assert denied.value.code == (
                    "skill_unavailable" if denial == "unavailable" else "skill_authorization_denied"
                )
                assert storage.commits == committed
                assert storage.rollbacks == 1
                assert session.snapshot() == snapshot
                assert storage._states[session.id] == snapshot
                assert peer.model_requests == 0
                assert not peer.closed
                result = await session.run("The following prompt succeeds")
                assert result.final_output == "Unchanged string turn"
                assert storage.commits == committed + 1
                assert session.snapshot() == storage._states[session.id]
                assert peer.model_requests == 1

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("failure", ["acquire", "rollback", "commit"])
def test_storage_failure_is_not_mistaken_for_healthy_admission_denial(tmp_path, failure):
    peer = AdmissionPeer()
    storage = ReplacingStorage()
    access = ["allow"]
    registry = SkillBundles({"admin/guide": inline()}, policy=lambda _: access[0])
    selected = registry.select("guide")

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path), storage=storage
            ) as session:
                await registry.materialize(selected.path, session=session, owner=lambda: "tenant")
                storage.failure = failure
                if failure == "rollback":
                    attempted = asyncio.create_task(session.run(selected))
                    await peer.verifying.wait()
                    access[0] = "deny"
                    peer.verified.set()
                else:
                    attempted = asyncio.create_task(session.run("A plain turn"))
                with pytest.raises(
                    OSError,
                    match=f"storage {failure if failure != 'acquire' else 'acquisition'} failure",
                ):
                    await attempted
                assert peer.closed
                with pytest.raises(EngineError, match="closed"):
                    await session.run("Cannot reuse a failed storage session")

    asyncio.run(asyncio.wait_for(run(), 5))


def test_storage_acquisition_failure_during_interrupt_still_closes_session(tmp_path):
    peer = Peer()
    storage = ReplacingStorage()
    entered, release = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def broken_lock(_session_id):
        entered.set()
        await release.wait()
        raise OSError("Synthetic interrupted storage failure")
        yield  # pragma: no cover

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path), storage=storage
            ) as session:
                with patch.object(storage, "lock", broken_lock):
                    attempted = asyncio.create_task(session.run("A plain turn"))
                    await entered.wait()
                    asyncio.get_running_loop().call_soon(release.set)
                    with pytest.raises(OSError, match="interrupted storage"):
                        await session.interrupt()
                    with pytest.raises(OSError, match="interrupted storage"):
                        await attempted
                assert not any(request.get("method") == "run" for request in peer.requests)
                assert peer.closed
                with pytest.raises(EngineError, match="closed"):
                    await session.run("Cannot reuse a failed storage session")

    asyncio.run(asyncio.wait_for(run(), 5))


def test_attempted_transport_failure_remains_fatal_when_interrupt_races_send(tmp_path):
    peer = Peer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                send = peer.send

                def broken_send(message):
                    if json.loads(message).get("method") == "run":
                        session._turn.control.interrupt()
                        raise OSError("Synthetic send failure")
                    send(message)

                with patch.object(peer, "send", broken_send):
                    with pytest.raises(EngineError, match="send failure"):
                        await session.run("A plain turn")
                assert peer.closed
                with pytest.raises(EngineError, match="closed"):
                    await session.run("Cannot reuse a failed transport")

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("revoke", ["first_policy", "second_policy", "owner", "policy_error"])
def test_executor_verification_checkpoint_rechecks_every_live_binding(tmp_path, revoke):
    access = {"admin/guide": "allow", "plugin/guide": "allow"}
    owner = ["tenant"]

    def policy(source):
        if access[source] == "error":
            raise RuntimeError("synthetic private policy diagnostic")
        return access[source]

    registry = SkillBundles({source: inline() for source in access}, policy=policy)
    selected = [registry.select("guide", path=source) for source in access]
    peer = AdmissionPeer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                for selection in selected:
                    await registry.materialize(
                        selection.path, session=session, owner=lambda: owner[0]
                    )
                snapshot = session.snapshot()
                attempted = asyncio.create_task(session.run(selected))
                await peer.verifying.wait()
                if revoke == "owner":
                    owner[0] = "other"
                elif revoke == "policy_error":
                    access["admin/guide"] = "error"
                else:
                    access["admin/guide" if revoke == "first_policy" else "plugin/guide"] = "deny"
                peer.verified.set()
                with pytest.raises(RunError) as denied:
                    await attempted
                assert denied.value.code == "skill_authorization_denied"
                assert "private policy" not in str(denied.value)
                assert peer.model_requests == 0
                assert session.snapshot() == snapshot
                # Neither denial nor an app callback failure poisons the healthy session.
                await session.run("A healthy plain turn")
                owner[0] = "tenant"
                access.update(dict.fromkeys(access, "allow"))
                await session.run(selected)
                assert peer.model_requests == 2

    asyncio.run(asyncio.wait_for(run(), 5))


def test_cancelling_suspended_executor_verification_leaves_session_healthy(tmp_path):
    registry = SkillBundles({"admin/guide": inline()}, policy=lambda _: "allow")
    selected = registry.select("guide")
    peer = AdmissionPeer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                await registry.materialize(selected.path, session=session, owner=lambda: "tenant")
                attempted = asyncio.create_task(session.run(selected))
                await peer.verifying.wait()
                attempted.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await attempted
                assert peer.model_requests == 0
                await session.run("Still healthy")
                assert peer.model_requests == 1

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("barrier", ["storage", "source"])
@pytest.mark.parametrize("stop", ["cancel", "interrupt"])
def test_stop_before_dispatch_preserves_session_and_checkpoint(tmp_path, barrier, stop):
    from contextlib import asynccontextmanager

    from openai_agents.codex import InMemorySessionStorage
    from openai_agents.codex._threads import run_sync

    entered = asyncio.Event()
    release = asyncio.Event()

    class Storage(InMemorySessionStorage):
        armed = False

        @asynccontextmanager
        async def lock(self, session_id):
            async with super().lock(session_id) as record:
                if self.armed:
                    self.armed = False
                    entered.set()
                    await release.wait()
                yield record

    async def source_read(function, **kwargs):
        entered.set()
        await release.wait()
        return await run_sync(function, **kwargs)

    peer = Peer()
    storage = Storage()
    registry = SkillBundles({"admin/guide": inline()}, policy=lambda _: "allow")

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path), storage=storage
            ) as session:
                value = "An ordinary prompt"
                if barrier == "source":
                    await registry.materialize(
                        "admin/guide", session=session, owner=lambda: "tenant"
                    )
                    value = registry.select("guide")
                storage.armed = barrier == "storage"
                snapshot = session.snapshot()
                with patch(
                    "openai_agents.codex._threads.run_sync",
                    source_read if barrier == "source" else run_sync,
                ):
                    attempted = asyncio.create_task(session.run(value))
                    await entered.wait()
                    if stop == "cancel":
                        attempted.cancel()
                        asyncio.get_running_loop().call_soon(release.set)
                        with pytest.raises(asyncio.CancelledError):
                            await attempted
                    else:

                        async def interrupt():
                            # Mark the stop before releasing the barrier.
                            asyncio.get_running_loop().call_soon(release.set)
                            await session.interrupt()

                        await interrupt()
                        with pytest.raises(RunError) as interrupted:
                            await attempted
                        assert interrupted.value.code == "turn_aborted"
                assert session.snapshot() == snapshot
                assert not any(r.get("method") == "run" for r in peer.requests)
                assert not peer.closed
                await session.run("The next prompt succeeds")

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("case", ["blank", "mixed_userlist", "skill_userlist"])
def test_public_sequence_has_usable_input_and_accepts_userlist(tmp_path, case):
    from collections import UserList

    registry = SkillBundles({"admin/guide": inline()}, policy=lambda _: "allow")
    peer = Peer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                if case == "blank":
                    with pytest.raises(RunError) as invalid:
                        await session.run(["  ", ""])
                    assert invalid.value.code == "invalid_input"
                    assert not any(r.get("method") == "run" for r in peer.requests)
                    await session.run("Still usable")
                else:
                    await registry.materialize(
                        "admin/guide", session=session, owner=lambda: "tenant"
                    )
                    parts = [registry.select("guide")]
                    if case == "mixed_userlist":
                        parts.insert(0, "  Apply this guide")
                    # UserList is within the public Sequence contract; stream snapshots its members.
                    async for _ in session.stream(UserList(parts)):
                        pass
                    dispatched = next(
                        r["params"]["input"] for r in peer.requests if r.get("method") == "run"
                    )
                    assert dispatched[-1]["type"] == "skill"

    asyncio.run(run())


def test_repeated_materialization_retires_only_the_same_source_binding(tmp_path):
    registry = SkillBundles(
        {"admin/guide": inline(), "plugin/guide": inline()}, policy=lambda _: "allow"
    )
    peer = Peer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                previous = await registry.materialize(
                    "admin/guide", session=session, owner=lambda: "tenant"
                )
                sibling = await registry.materialize(
                    "plugin/guide", session=session, owner=lambda: "tenant"
                )
                for _ in range(3):
                    latest = await registry.materialize(
                        "admin/guide", session=session, owner=lambda: "tenant"
                    )
                    requests = [
                        r["params"] for r in peer.requests if r.get("method") == "materialize_skill"
                    ]
                    staged = {request["directory"]: request for request in requests}
                    assert requests[-1]["previous"] == {
                        "directory": previous.path,
                        "owner": staged[previous.path]["owner"],
                    }
                    previous = latest
                await session.run(registry.select("guide", path="plugin/guide"))
                wire = next(r["params"]["input"] for r in peer.requests if r.get("method") == "run")
                assert wire[0]["directory"] == sibling.path

    asyncio.run(run())


def test_lazy_source_removed_during_executor_verification_is_not_admitted(tmp_path):
    source = tmp_path / "source"
    for name, content in FILES.items():
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    registry = SkillBundles(
        {
            "admin/guide": SkillBundle.directory(
                source, name="guide", description="Guide", reviewed=DIGESTS
            )
        },
        policy=lambda _: "allow",
    )
    selected = registry.select("guide")
    peer = AdmissionPeer()

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                await registry.materialize(selected.path, session=session, owner=lambda: "tenant")
                attempted = asyncio.create_task(session.run(selected))
                await peer.verifying.wait()
                (source / "SKILL.md").unlink()
                peer.verified.set()
                with pytest.raises(RunError) as denied:
                    await attempted
                assert denied.value.code == "skill_authorization_denied"
                assert peer.model_requests == 0
                await session.run("Healthy after source withdrawal")
                assert peer.model_requests == 1

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("stop", ["owner", "cancel"])
def test_final_lazy_read_rechecks_owner_and_honors_cancellation(tmp_path, stop):
    from openai_agents.codex._threads import run_sync

    source = tmp_path / "source"
    for name, content in FILES.items():
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    registry = SkillBundles(
        {
            "admin/guide": SkillBundle.directory(
                source, name="guide", description="Guide", reviewed=DIGESTS
            )
        },
        policy=lambda _: "allow",
    )
    selected = registry.select("guide")
    owner = ["tenant"]
    peer = AdmissionPeer()
    reading = asyncio.Event()
    release = asyncio.Event()

    async def read(function, **kwargs):
        if peer.verified.is_set():
            reading.set()
            await release.wait()
        return await run_sync(function, **kwargs)

    async def run():
        with transport(peer):
            async with Agent(model="test").session(
                environment=LocalEnvironment(workspace_directory=tmp_path)
            ) as session:
                await registry.materialize(selected.path, session=session, owner=lambda: owner[0])
                with patch("openai_agents.codex._threads.run_sync", read):
                    attempted = asyncio.create_task(session.run(selected))
                    await peer.verifying.wait()
                    peer.verified.set()
                    await reading.wait()
                    if stop == "owner":
                        owner[0] = "other"
                        release.set()
                        with pytest.raises(RunError) as denied:
                            await attempted
                        assert denied.value.code == "skill_authorization_denied"
                    else:
                        attempted.cancel()
                        asyncio.get_running_loop().call_soon(release.set)
                        with pytest.raises(asyncio.CancelledError):
                            await attempted
                assert peer.model_requests == 0
                await session.run("Healthy after final read")
                assert peer.model_requests == 1

    asyncio.run(asyncio.wait_for(run(), 5))
