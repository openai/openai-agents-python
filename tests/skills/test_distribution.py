from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import stat
import zipfile
from pathlib import Path
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI

from agents import Agent, Runner, RunState, UserError
from agents.decorators import tool
from agents.plugins import Plugin
from agents.skills import GitSource, Skill
from agents.testing import (
    ModelStep,
    ScriptedModel,
    assistant_message,
    function_call,
)

BODY = "---\nname: status\ndescription: Check refunds\n---\nRefund marker"
MANIFEST = json.dumps(
    {"$schema": "https://agent-plugins.org/schemas/1.1.0/plugin.schema.json", "name": "returns"}
)
FILES = {"plugin.json": MANIFEST, "skills/status/SKILL.md": BODY}
SHA = "a" * 40


def bundle(files: dict[str, str], link: bool = False) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, body in files.items():
            archive.writestr(name, body)
        if link:
            entry = zipfile.ZipInfo("sibling")
            entry.external_attr = stat.S_IFLNK << 16
            archive.writestr(entry, "SKILL.md")
    return stream.getvalue()


@pytest.mark.asyncio
async def test_snapshots_have_one_catalog_and_no_implicit_tools(tmp_path: Path) -> None:
    for name, content in FILES.items():
        file = tmp_path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content.encode("utf-8"))
    path = tmp_path / "skills/status"
    package = Plugin.from_directory(tmp_path)
    assert Plugin.from_zip(bundle({"skills/": "", "skills/status/": "", **FILES})) == package
    archive = bundle({**FILES, "skills/status/scripts/run.py": "unused", "hooks.json": "{}"})
    loaded = Plugin.from_zip(
        archive, expected_sha256=hashlib.sha256(archive).hexdigest(), allow_resources=False
    )
    assert loaded.skills == Plugin.from_directory(tmp_path, allow_resources=False).skills
    assert loaded.sha256 == package.sha256
    assert not loaded.servers and loaded.skipped == ("Executable hooks are unsupported.",)
    direct = Skill("status", description="Check refunds", markdown=BODY, source="returns")
    for skill in (
        Skill.from_markdown(BODY, source="returns"),
        Skill.from_file(path / "SKILL.md", source="returns"),
        Skill.from_directory(path, source="returns"),
        Skill.from_zip(archive, subpath="skills/status", source="returns", allow_resources=False),
        Skill.from_zip(bundle({"one/SKILL.md": BODY}), source="returns"),
        loaded.skills[0],
    ):
        assert (
            skill.markdown == direct.markdown
            and skill.sha256 == hashlib.sha256(BODY.encode()).hexdigest()
        )
        assert (skill.name, skill.source, skill.description) == (
            direct.name,
            direct.source,
            direct.description,
        )
    prompts = []
    for agent in (
        Agent(name="Desk", skills=[direct]),
        Agent(name="Desk", plugins=[package]),
        Agent(name="Desk", plugins=[loaded]),
    ):
        model = ScriptedModel(
            [
                [function_call("read_skill", {"skill_name": "status"}, call_id="read")],
                [assistant_message("ok")],
            ]
        )
        await Runner.run(agent.clone(model=model), "refund")
        prompts.append(model.calls[0].system_instructions)
        assert [t.name for t in model.calls[0].tools] == ["read_skill"]
        assert "Refund marker" in str(model.calls[1].input)
    assert prompts[0] == prompts[1] == prompts[2]


@pytest.mark.parametrize(
    "extra",
    [
        "../x",
        "/absolute",
        "D:/a",
        "./x",
        "x//y",
        "skill.md",
        "SKILL.md/file",
        "x/../a",
    ],
)
def test_unsafe_package_path(extra: str) -> None:
    with pytest.raises(UserError):
        Skill.from_zip(bundle({"SKILL.md": BODY, extra: "x"}))


def test_zip_rejects_backslash_in_entry_name() -> None:
    # Windows zipfile normalizes backslashes on write. Set the raw name in both ZIP headers.
    data = bundle({"SKILL.md": BODY, "dir/file": "x"}).replace(b"dir/file", b"dir\\file")
    with pytest.raises(UserError):
        Skill.from_zip(data)


def test_zip_paths_load_the_same_snapshot_as_bytes(tmp_path: Path) -> None:
    data = bundle({**FILES, "skills/status/references/rules.txt": "approved"})
    digest = hashlib.sha256(data).hexdigest()
    path = tmp_path / "returns.zip"
    path.write_bytes(data)
    skill = Skill.from_zip(str(path), subpath="skills/status", expected_sha256=digest)
    plugin = Plugin.from_zip(data=path, expected_sha256=digest)
    path.unlink()

    assert skill == Skill.from_zip(data=data, subpath="skills/status")
    assert plugin == Plugin.from_zip(data)
    assert skill.markdown == BODY
    assert plugin.skills[0].resource_bytes("references/rules.txt") == b"approved"


def test_zip_paths_enforce_file_and_archive_checks(tmp_path: Path) -> None:
    path = tmp_path / "returns.zip"
    path.write_bytes(bundle(FILES))
    with pytest.raises(UserError, match="digest"):
        Plugin.from_zip(str(path), expected_sha256="0" * 64)
    link = tmp_path / "link.zip"
    link.symlink_to(path)
    with pytest.raises(UserError, match="regular file"):
        Skill.from_zip(link, subpath="skills/status")
    with path.open("wb") as stream:
        stream.truncate(16 * 1024 * 1024 + 1)
    with pytest.raises(UserError, match="16 MiB"):
        Plugin.from_zip(path)


def test_invalid_archives() -> None:
    for data in (
        b"bad",
        bundle({"a/SKILL.md": BODY, "b/SKILL.md": BODY}),
        bundle({"SKILL.md": BODY}, True),
        bundle({"SKILL.md": BODY, "data": "a" * (16 * 1024 * 1024)}),
        bundle({"SKILL.md": BODY, **{str(i): "" for i in range(1024)}}),
    ):
        with pytest.raises(UserError):
            Skill.from_zip(data)
    with pytest.raises(UserError, match="digest"):
        Plugin.from_zip(bundle(FILES), expected_sha256="0" * 64)
    with pytest.raises(UserError):
        Plugin.from_zip(bundle({"plugin.json": "{}"}))


@pytest.mark.asyncio
async def test_public_github_import_owns_one_client_per_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Use the real HTTP client with a fixture transport to observe ownership and wire requests.
    client_type = httpx2.AsyncClient
    clients: list[httpx2.AsyncClient] = []
    started = asyncio.Event()
    files = {**FILES, "SKILL.md": BODY, "skills/status/references/rules.txt": "approved"}

    async def serve(request: httpx2.Request) -> httpx2.Response:
        assert request.url.host == "api.github.com"
        assert "Authorization" not in request.headers
        path = request.url.path.removeprefix("/repos/team/public/")
        if path == "commits/blocked":
            started.set()
            await asyncio.Event().wait()
        if path == "commits/missing":
            return httpx2.Response(404)
        tree = "1" * 40
        entries = [
            {"type": "blob", "mode": "100644", "path": name, "sha": str(i) * 40}
            for i, name in enumerate(files, 2)
        ]
        objects = {
            "commits/main": {"sha": SHA},
            "git/commits/" + SHA: {"sha": SHA, "tree": {"sha": tree}},
            "git/trees/" + tree: {"sha": tree, "truncated": False, "tree": entries},
            **{
                "git/blobs/" + entry["sha"]: {
                    "sha": entry["sha"],
                    "encoding": "base64",
                    "content": base64.b64encode(files[entry["path"]].encode()).decode(),
                }
                for entry in entries
            },
        }
        return httpx2.Response(200, json=objects[path])

    def make_client(**kwargs: Any) -> httpx2.AsyncClient:
        client = client_type(transport=httpx2.MockTransport(serve), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx2, "AsyncClient", make_client)
    with pytest.raises(UserError):
        GitSource.github("missing-owner")
    source = GitSource.github("team/public")
    assert not clients
    async with client_type(base_url="https://api.github.com") as supplied:
        assert source.origin == GitSource.github("team/public", client=supplied).origin

    pending = asyncio.create_task(Plugin.from_git(source, ref="blocked"))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        package = await Plugin.from_git(source, ref="main")
        assert package.revision == SHA
        assert package.skills[0].resource_bytes("references/rules.txt") == b"approved"
        assert len(clients) == 2 and not clients[0].is_closed and clients[1].is_closed
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert clients[0].is_closed
    with pytest.raises(UserError, match="pinned Git"):
        await Skill.from_git(source, ref="missing")
    assert clients[2].is_closed
    skill = await Skill.from_git(source, ref="main")
    assert skill.markdown == BODY and skill.revision == SHA
    assert len(clients) == 4 and all(client.is_closed for client in clients)


@pytest.mark.asyncio
async def test_pinned_private_git_and_enterprise_base(tmp_path: Path) -> None:
    calls = []
    revision = SHA

    async def resolve(ref: str) -> str:
        return revision if ref == "release" else ref

    async def fetch(sha: str, subpath: str) -> bytes:
        nonlocal revision
        calls.append((sha, subpath))
        revision = "b" * 40
        return bundle(FILES if subpath == "package" else {"SKILL.md": BODY})

    git = GitSource(resolve=resolve, fetch=fetch)
    package = await Plugin.from_git(git, ref="release", subpath="package")
    skill = await Skill.from_git(git, ref="release", subpath="package/skills/status")
    assert calls == [(SHA, "package"), ("b" * 40, "package/skills/status")]
    assert package.revision == package.skills[0].revision == SHA
    assert skill.revision == "b" * 40 and skill.markdown == BODY
    with pytest.raises(UserError):
        await Skill.from_git(git, ref="release", subpath="../bad")
    assert len(calls) == 2
    pinned = await Skill.from_git(git, ref=SHA, subpath="package/skills/status")
    assert calls[-1] == (SHA, "package/skills/status")
    assert pinned.sha256 == package.skills[0].sha256
    assert package.sha256 == Plugin.from_zip(bundle(FILES)).sha256

    files = FILES.copy()
    incomplete: list[dict[str, str]] = []
    hosts = []

    # Exercise the real client on an isolated, authenticated enterprise transport.
    def serve(request: httpx2.Request) -> httpx2.Response:
        hosts.append(request.url.host)
        assert request.url.host == "forge.invalid"
        if request.headers.get("Authorization") != "test-only":
            return httpx2.Response(403, text="private failure")
        base = "/api/v3/repos/team/secret/"
        assert request.url.path.startswith(base)
        assert request.url.params["api-version"] == "1"
        if request.url.path == base + "git/trees/" + "2" * 40:
            assert request.url.params["recursive"] == "1"
        else:
            assert "recursive" not in request.url.params
        obj = {
            "commits/release": {"sha": SHA},
            "git/commits/" + SHA: {"sha": SHA, "tree": {"sha": "1" * 40}},
            "git/trees/" + "1" * 40: {
                "sha": "1" * 40,
                "truncated": False,
                "tree": [{"type": "tree", "path": "billing", "sha": "2" * 40}],
            },
            "git/trees/" + "2" * 40: {
                "sha": "2" * 40,
                "truncated": False,
                "tree": [
                    {"type": "blob", "mode": "100644", "path": name, "sha": str(i) * 40}
                    for i, name in enumerate(files, 3)
                ]
                + incomplete,
            },
            **{
                "git/blobs/" + str(i) * 40: {
                    "sha": str(i) * 40,
                    "encoding": "base64",
                    "content": base64.b64encode(text.encode()).decode(),
                }
                for i, text in enumerate(files.values(), 3)
            },
        }[request.url.path.removeprefix(base)]
        return httpx2.Response(200, json=obj)

    async with httpx2.AsyncClient(
        base_url="https://forge.invalid/api/v3/",
        params={"api-version": "1"},
        transport=httpx2.MockTransport(serve),
    ) as client:
        source = GitSource.github("team/secret", client=client)
        with pytest.raises(UserError) as denied:
            await Plugin.from_git(source, ref="release", subpath="billing")
        assert denied.value.__context__ is None and "private" not in str(denied.value)
        client.headers["Authorization"] = "test-only"
        base_url = client.base_url
        client.base_url = "http://other.invalid/"
        with pytest.raises(UserError):
            await Plugin.from_git(source, ref="release", subpath="billing")
        assert hosts == ["forge.invalid"]
        client.base_url = base_url
        imported = await Plugin.from_git(source, ref="release", subpath="billing")
        assert imported == package
        assert "secret" not in repr(imported)
        files["skills/status/references/rules.txt"] = "verified"
        sparse = await Plugin.from_git(
            source, ref="release", subpath="billing", allow_resources=False
        )
        with pytest.raises(KeyError):
            sparse.skills[0].resource_bytes("references/rules.txt")
        rich = await Plugin.from_git(source, ref="release", subpath="billing")
        assert rich.skills[0].resource_bytes("references/rules.txt") == b"verified"
        del files["skills/status/references/rules.txt"]
        incomplete.extend(
            [
                {"type": "tree", "path": "skills/empty", "sha": "5" * 40},
                {"type": "tree", "path": "skills/partial", "sha": "6" * 40},
                {
                    "type": "blob",
                    "path": "skills/partial/README.md",
                    "mode": "100644",
                    "sha": "7" * 40,
                },
            ]
        )
        partial = await Plugin.from_git(source, ref="release", subpath="billing")
        archive = Plugin.from_zip(
            bundle({**FILES, "skills/empty/": "", "skills/partial/README.md": "unused"})
        )
        assert (
            partial.skipped == archive.skipped == ("Invalid skill: empty", "Invalid skill: partial")
        )
        assert partial.skills == imported.skills

        files = {"plugin.json": MANIFEST, "skills": "not a directory"}
        incomplete[:] = [
            {"type": "tree", "path": "hooks.json", "sha": "8" * 40},
            {"type": "tree", "path": "mcp.json", "sha": "9" * 40},
        ]
        for filename, text in files.items():
            (tmp_path / filename).write_text(text)
        (tmp_path / "hooks.json").mkdir()
        (tmp_path / "mcp.json").mkdir()
        (tmp_path / "mcp.json/README.md").write_text("unused")
        local = Plugin.from_directory(tmp_path)
        assert local.skipped == (
            "Invalid skills directory.",
            "Invalid mcp.json.",
            "Executable hooks are unsupported.",
        )
        archive = Plugin.from_zip(
            bundle({**files, "hooks.json/": "", "mcp.json/README.md": "unused"})
        )
        malformed = await Plugin.from_git(source, ref="release", subpath="billing")
        assert archive.skipped == malformed.skipped == local.skipped


@pytest.mark.asyncio
async def test_openai_import_client_selection_and_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    from agents import set_default_openai_client, set_default_openai_key
    from agents.skills import _openai_source

    # Exercise the real version and download clients without allowing network requests.
    created: list[AsyncOpenAI] = []
    started = asyncio.Event()

    async def serve(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path.endswith("/blocked"):
            started.set()
            await asyncio.Event().wait()
        if path.endswith("/missing"):
            return httpx2.Response(404, json={"error": {"message": "absent"}})
        if path.endswith("/content"):
            return httpx2.Response(200, content=bundle({"SKILL.md": BODY + request.url.host}))
        data = {
            "id": "skill_test",
            "created_at": 1,
            "name": "status",
            "description": "Check refunds",
        }
        if path.endswith("/skill_test"):
            return httpx2.Response(200, json=dict(data, object="skill", default_version="1"))
        return httpx2.Response(
            200, json=dict(data, object="skill.version", skill_id="skill_test", version="1")
        )

    def make_client(host: str, **kwargs: Any) -> AsyncOpenAI:
        return AsyncOpenAI(
            **kwargs,
            base_url=f"https://{host}.invalid/v1/",
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(serve)),
        )

    def temporary_client(**kwargs: Any) -> AsyncOpenAI:
        client = make_client("temporary", **kwargs)
        created.append(client)
        return client

    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.setattr(_openai_source, "AsyncOpenAI", temporary_client)
    skill = await Skill.from_openai("skill_test")
    assert skill.markdown == BODY + "temporary.invalid"
    assert len(created) == 1 and created[0].is_closed()

    monkeypatch.delenv("OPENAI_API_KEY")
    set_default_openai_key("test-only", use_for_tracing=False)
    with pytest.raises(UserError, match="resolve"):
        await Skill.from_openai("missing")
    assert created[1].is_closed()

    pending = asyncio.create_task(Skill.from_openai("blocked"))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert created[2].is_closed()

    async with (
        make_client("default", api_key="test-only") as default,
        make_client("explicit", api_key="test-only") as explicit,
    ):
        set_default_openai_client(default, use_for_tracing=False)
        selected = await Skill.from_openai("skill_test", client=explicit, manual_only=True)
        assert selected.manual_only
        assert selected.markdown == BODY + "explicit.invalid"
        configured = await Skill.from_openai(skill_id="skill_test")
        assert configured.markdown == BODY + "default.invalid"
        with pytest.raises(UserError, match="resolve"):
            await Skill.from_openai("missing")
        assert not default.is_closed() and not explicit.is_closed()
        assert len(created) == 3


@pytest.mark.asyncio
async def test_openai_version_pinning_and_permissions() -> None:
    paths: list[str] = []
    default = "1"

    def serve(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        paths.append(path)
        if path.endswith("/3"):
            return httpx2.Response(404, json={"error": {"message": "absent"}})
        if path.endswith("/4"):
            path = path[:-1] + "1"
        if path.endswith("/6/content"):
            return httpx2.Response(403, json={"error": {"message": "private package details"}})
        if path.endswith("content"):
            body = BODY.replace("status", "other") if path.endswith("/5/content") else BODY
            return httpx2.Response(
                200, content=bundle({"status/SKILL.md": body + path.split("/")[-2]})
            )
        data = {
            "id": "skill_test",
            "created_at": 1,
            "name": "status",
            "description": "Check refunds",
        }
        if path.endswith("skill_test"):
            return httpx2.Response(
                200, json=dict(data, object="skill", default_version=default, latest_version="2")
            )
        return httpx2.Response(
            200,
            json=dict(
                data, object="skill.version", skill_id="skill_test", version=path.split("/")[-1]
            ),
        )

    # No request can reach the network. The SDK owns version selection and streaming conversion.
    def make_client() -> AsyncOpenAI:
        return AsyncOpenAI(
            api_key="test-only",
            base_url="https://mock.invalid/v1/",
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(serve)),
        )

    async with make_client() as client:
        default = "1"
        current = await Skill.from_openai("skill_test", client=client)
        assert current.revision == "1" and current.markdown == BODY + "1"
        latest = await Skill.from_openai("skill_test", client=client, version="latest")
        assert latest.revision == "2" and latest.markdown == BODY + "2"
        for version in ("3", "4", "5"):
            paths.clear()
            with pytest.raises(UserError, match="resolve|unavailable"):
                await Skill.from_openai("skill_test", client=client, version=version)
            assert all("/versions/" + version in path for path in paths)
            assert len(paths) == (2 if version == "5" else 1)

        paths.clear()
        with pytest.raises(UserError, match="Pinned skill content unavailable") as error:
            await Skill.from_openai("skill_test", client=client, version="6")
        assert paths[-1] == "/v1/skills/skill_test/versions/6/content"
        assert error.value.__context__ is None
        assert error.value.__cause__ is None
        assert "private package details" not in str(error.value)

        @tool(needs_approval=True)
        def confirm() -> str:
            return "confirmed"

        default = "2"
        pinned = await Skill.from_openai("skill_test", client=client)
        model = ScriptedModel(
            [
                [function_call("confirm", {}, call_id="ask")],
                [function_call("read_skill", {"skill_name": "status"}, call_id="read")],
                [assistant_message("done")],
            ]
        )
        agent = Agent(name="Desk", skills=[pinned], tools=[confirm], model=model)
        paused = await Runner.run(agent, "check")
        snapshot = paused.to_state().to_string()
        default = "1"
        changed = await Skill.from_openai("skill_test", client=client)
        with pytest.raises(UserError, match="pinned"):
            await RunState.from_string(agent.clone(skills=[changed]), snapshot)
        paths.clear()
        explicit = await Skill.from_openai("skill_test", client=client, version="2")
    # Reading after the source client closes must use only the pinned snapshot.
    original_agent = agent.clone(skills=[explicit])
    state = await RunState.from_string(original_agent, snapshot)
    state.approve(state.get_interruptions()[0])
    await Runner.run(original_agent, state)
    assert paths == [
        "/v1/skills/skill_test/versions/2",
        "/v1/skills/skill_test/versions/2/content",
    ]
    assert latest.markdown in str(model.calls[-1].input).replace("\\n", "\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("with_skill", [False, True])
async def test_provider_checkpoint_with_optional_skill_catalog(with_skill: bool) -> None:
    model = ScriptedModel([ModelStep(checkpoint_reason="yield"), [assistant_message("done")]])
    agent = Agent(
        name="Desk", model=model, skills=[Skill.from_markdown(BODY)] if with_skill else []
    )
    paused = await Runner.run(agent, "Check my refund")
    saved = paused.to_state().to_json()
    assert saved["$schemaVersion"] == ("1.30" if with_skill else "1.29")
    assert ("skill_catalog_digest" in saved) is with_skill
    if with_skill:
        with pytest.raises(UserError, match="skill catalog schema"):
            await RunState.from_json(agent, {**saved, "$schemaVersion": "1.29"})
    state = await RunState.from_json(agent, saved)
    assert state.checkpoint_reason == "yield"
    assert (await Runner.run(agent, state)).final_output == "done"
    assert len(model.calls) == 2


@pytest.mark.asyncio
async def test_nested_catalog_protects_the_outer_approval_checkpoint() -> None:
    @tool(needs_approval=True)
    def confirm() -> str:
        return "confirmed"

    child = Agent(
        name="Billing",
        tools=[confirm],
        skills=[Skill.from_markdown(BODY)],
        model=ScriptedModel(
            [[function_call("confirm", {}, call_id="confirm")], [assistant_message("ok")]]
        ),
    )
    parent = Agent(
        name="Desk",
        tools=[child.as_tool("ask", "Ask billing")],
        model=ScriptedModel(
            [[function_call("ask", {"input": "Check"}, call_id="ask")], [assistant_message("done")]]
        ),
    )
    paused = await Runner.run(parent, "Check my refund")
    saved = paused.to_state().to_json()
    nested = saved["last_processed_response"]["functions"][0]["agent_run_state"]
    assert saved["$schemaVersion"] == nested["$schemaVersion"] == "1.30"
    downgraded = {**saved, "$schemaVersion": "1.29"}
    del downgraded["skill_catalog_digest"]
    with pytest.raises(UserError, match="skill catalog schema"):
        await RunState.from_json(parent, downgraded)
    state = await RunState.from_json(parent, saved)
    state.approve(state.get_interruptions()[0])
    assert (await Runner.run(parent, state)).final_output == "done"


@pytest.mark.parametrize("bom_file", [None, "plugin.json", "mcp.json"])
def test_zip_grants_require_matching_application_client(
    tmp_path: Path, bom_file: str | None
) -> None:
    from agents.mcp import MCPServerStreamableHttp

    url = "https://returns.invalid/mcp"
    config = {
        "$schema": "https://agent-plugins.org/schemas/1.1.0/mcp.schema.json",
        "mcpServers": {
            "returns": {"type": "streamable-http", "url": url},
            "process": {"type": "stdio", "command": "unused"},
        },
    }
    files = {**FILES, "mcp.json": json.dumps(config), "skills/invalid/SKILL.md": "bad"}
    if bom_file is not None:
        files[bom_file] = "\ufeff" + files[bom_file]
    for name, content in files.items():
        file = tmp_path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content.encode("utf-8"))
    client = MCPServerStreamableHttp(params={"url": url}, name="returns")
    data = bundle(files)
    assert not Plugin.from_zip(data).servers
    grants = {"returns": client, "process": client}
    loaded = Plugin.from_zip(data, servers=grants)
    assert loaded == Plugin.from_directory(tmp_path, servers=grants)
    assert loaded.servers == (client,) and len(loaded.skipped) == 2
    other_url = "https://other.invalid/mcp"
    other = MCPServerStreamableHttp(params={"url": other_url}, name="returns")
    sibling = bundle({**files, "mcp.json": files["mcp.json"].replace(url, other_url)})
    denied = Plugin.from_zip(sibling, alias="other", servers=grants)
    assert not denied.servers and denied.sha256 == loaded.sha256
    approved = Plugin.from_zip(sibling, alias="other", servers={"returns": other})
    assert approved.servers == (other,)
    assert approved.sha256 == denied.sha256
    assert Agent(name="Desk", plugins=[loaded, denied]).plugins == (loaded, denied)


def test_stored_template_zip_does_not_count_as_outer_records() -> None:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as outer:
        outer.writestr("SKILL.md", BODY)
        outer.writestr("assets/template.zip", bundle({str(i): "" for i in range(1023)}))
    assert Skill.from_zip(stream.getvalue()).markdown == BODY


@pytest.mark.parametrize(
    ("cancel_at", "delete_fails"),
    [(None, False), (None, True), ("import", True), ("create", False)],
)
async def test_openai_example_cleanup(
    cancel_at: str | None, delete_fails: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    from examples.skills.openai_skills import run_demo

    calls: list[tuple[str, str]] = []
    pending = asyncio.Event()
    release = asyncio.Event()

    # Suspend a real client at the HTTP boundary after the server accepts the request.
    async def serve(request: httpx2.Request) -> httpx2.Response:
        calls.append((request.method, request.url.path))
        metadata = {"name": "parcel-dispatch", "description": "Parcel dispatch", "created_at": 1}
        if request.method == "POST":
            assert (
                b"parcel-dispatch/SKILL.md" in request.content and b"demo-code" in request.content
            )
            if cancel_at == "create":
                pending.set()
                await release.wait()
            return httpx2.Response(
                200,
                json=dict(
                    metadata,
                    object="skill",
                    id="skill_new",
                    default_version="1",
                    latest_version="1",
                ),
            )
        if request.url.path.endswith("/versions/1"):
            return httpx2.Response(
                200,
                json=dict(
                    metadata,
                    object="skill.version",
                    id="version_test",
                    skill_id="skill_new",
                    version="1",
                ),
            )
        if request.method == "DELETE":
            if delete_fails:
                return httpx2.Response(403, json={"error": {"message": "private diagnostic"}})
            return httpx2.Response(
                200, json={"object": "skill.deleted", "id": "skill_new", "deleted": True}
            )
        if cancel_at == "import":
            pending.set()
            await release.wait()
        return httpx2.Response(403, json={"error": {"message": "denied"}})

    async with AsyncOpenAI(
        api_key="test-only",
        base_url="https://mock.invalid/v1/",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(serve)),
    ) as client:
        task = asyncio.create_task(run_demo(client, code="demo-code"))
        if cancel_at:
            await asyncio.wait_for(pending.wait(), timeout=5)
            task.cancel("initial")
            if cancel_at == "create":
                # Let the owner receive the first cancellation while the POST is still blocked.
                await asyncio.sleep(0)
                task.cancel("shutdown")
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert task.cancelled()
        else:
            with pytest.raises(UserError, match="Could not resolve"):
                await task
    assert calls[0] == ("POST", "/v1/skills")
    assert calls[-1] == ("DELETE", "/v1/skills/skill_new")
    if cancel_at == "create":
        assert len(calls) == 2
    else:
        assert calls[1:-1] == [
            ("GET", "/v1/skills/skill_new/versions/1"),
            ("GET", "/v1/skills/skill_new"),
        ]
    output = capsys.readouterr()
    assert ("Deletion unconfirmed for temporary skill: skill_new" in output.err) is delete_fails
    assert "private diagnostic" not in output.err


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["file", "zip", "plugin"])
async def test_restore_after_local_policy_change(tmp_path: Path, kind: str) -> None:
    writes = []

    @tool(needs_approval=True)
    def refund() -> str:
        writes.append(30)
        return "recorded"

    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "status"}, call_id="read")],
            [function_call("refund", {}, call_id="write")],
            [assistant_message("done")],
        ]
    )

    def build(body: str) -> Agent[Any]:
        base = Agent(name="Desk", tools=[refund], model=model)
        if kind == "plugin":
            return base.clone(
                plugins=[Plugin.from_zip(bundle({**FILES, "skills/status/SKILL.md": body}))]
            )
        if kind == "zip":
            return base.clone(skills=[Skill.from_zip(bundle({"SKILL.md": body}))])
        path = tmp_path / "SKILL.md"
        path.write_text(body)
        return base.clone(skills=[Skill.from_file(path)])

    paused = await Runner.run(build(BODY), "Refund $30")
    saved = paused.to_state().to_json()
    assert "Refund marker" in str(model.calls[1].input)
    with pytest.raises(UserError, match="pinned"):
        await RunState.from_json(build(BODY + " changed"), saved)
    assert not writes
    agent = build(BODY)
    restored = await RunState.from_json(agent, saved)
    restored.approve(restored.get_interruptions()[0])
    await Runner.run(agent, restored)
    assert writes == [30]


@pytest.mark.asyncio
async def test_manual_imports_and_package_roots(tmp_path: Path) -> None:
    from agents import RunContextWrapper

    directory = tmp_path / "status"
    directory.mkdir()
    path = directory / "SKILL.md"
    path.write_bytes(BODY.encode("utf-8"))
    data = bundle({"SKILL.md": BODY})
    package = bundle(FILES)

    async def resolve(ref: str) -> str:
        return SHA

    async def fetch(sha: str, subpath: str) -> bytes:
        assert subpath == ""
        return data

    async def fetch_plugin(sha: str, subpath: str) -> bytes:
        assert subpath == ""
        return package

    git = GitSource(resolve=resolve, fetch=fetch)
    for skill in (
        Skill.from_directory(directory, manual_only=True),
        *Skill.from_directories(tmp_path, manual_only=True),
        Skill.from_file(path, manual_only=True),
        Skill.from_zip(data, subpath="", manual_only=True),
        await Skill.from_git(git, ref="main", subpath=None, manual_only=True),
    ):
        agent = Agent(name="Desk", skills=[skill])
        ctx = RunContextWrapper(context=None)
        assert await agent.get_system_prompt(ctx) is None
        selected = agent.clone(skill_config={"selected_skills": ["status"]})
        assert BODY in (await selected.get_system_prompt(ctx) or "")
    git = GitSource(resolve=resolve, fetch=fetch_plugin)
    assert Plugin.from_zip(package, subpath="") == Plugin.from_zip(package)
    assert await Plugin.from_git(git, ref="main", subpath=None) == await Plugin.from_git(
        git, ref="main", subpath=""
    )
    with pytest.raises(UserError, match="relative package path"):
        Skill.from_zip(data, subpath=".")


def test_document_errors_and_leading_blank_lines(tmp_path: Path) -> None:
    original = "\r\n  \n" + BODY
    skill = Skill.from_markdown(original)
    assert skill.name == "status" and skill.markdown == original
    assert skill.sha256 == hashlib.sha256(original.encode()).hexdigest()
    for bad, reason in [
        ("Private content", "front matter"),
        ("---\nname: status", "front matter"),
        ("---\ndescription: Private\n---\nText", "missing.*name"),
        ("---\nname: status\n---\nText", "missing.*description"),
        (BODY.replace("status", "Private name"), "identifier"),
    ]:
        with pytest.raises(UserError, match=reason) as error:
            Skill.from_markdown(bad)
        assert "Private" not in str(error.value)
    path = tmp_path / "SKILL.md"
    path.write_bytes(b"Private\xff")
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.write(path, "SKILL.md")
    for load in (lambda: Skill.from_zip(stream.getvalue()), lambda: Skill.from_file(path)):
        with pytest.raises(UserError, match="UTF-8") as error:
            load()
        assert error.value.__context__ is None


def test_plugin_permissions_use_local_names() -> None:
    with pytest.raises(UserError, match=r"allow_scripts\[1\].*unknown.*local"):
        Plugin.from_zip(bundle(FILES), allow_scripts=["status", "returns:status"])
