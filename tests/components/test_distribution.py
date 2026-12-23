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

from agents import Agent, FunctionTool, RunConfig, Runner, RunState, UserError
from agents.components import Plugin, Skill
from agents.components.sources import GitSource, SkillStore
from agents.decorators import tool
from agents.experimental.components import Skills
from agents.realtime import RealtimeAgent, RealtimeRunner
from agents.realtime.model_events import RealtimeModelToolCallEvent
from agents.realtime.model_inputs import RealtimeModelSendToolOutput
from agents.realtime.testing import ScriptedRealtimeModel
from agents.sandbox import SandboxAgent
from agents.testing import (
    ModelStep,
    ScriptedModel,
    assistant_message,
    function_call,
    scripted_sandbox_session,
)
from agents.tool_context import ToolContext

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
        "dir\\file",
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
        source = GitSource.github(client, "team/secret")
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

    allowed = True

    class EmptyStore(SkillStore):
        def __bool__(self) -> bool:
            return False

    store = EmptyStore(
        tenant="private-team", principal="private-user", authorize=lambda *_: allowed
    )

    # No request can reach the network. The SDK owns version selection and streaming conversion.
    def make_client() -> AsyncOpenAI:
        return AsyncOpenAI(
            api_key="test-only",
            base_url="https://mock.invalid/v1/",
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(serve)),
        )

    async with make_client() as old:
        original = await Skill.from_openai(old, "skill_test", store=store)
    assert len(paths) == 2
    paths.clear()
    async with make_client() as client:
        lazy = await Skill.from_openai(client, "skill_test", store=store)
        assert lazy == original
        default = "2"
        assert lazy.revision == "1" and not lazy.markdown and len(paths) == 2
        model = ScriptedModel(
            [
                [assistant_message("skip")],
                [function_call("read_skill", {"skill_name": "status"}, call_id="read")],
                [assistant_message("ok")],
            ]
        )
        agent = Agent(name="Desk", skills=[lazy], model=model).clone()
        with store.activate():
            await Runner.run(agent, "skip")
            assert len(paths) == 2
            base_url = client.base_url
            client.base_url = "https://other.invalid/v1/"
            ctx = ToolContext(
                context=None, tool_name="read_skill", tool_call_id="r", tool_arguments="{}"
            )
            reader = (await agent.get_all_tools(ctx))[0]
            assert isinstance(reader, FunctionTool)
            result = await reader.on_invoke_tool(ctx, '{"skill_name":"status"}')
            assert len(paths) == 2 and "marker1" not in result
            client.base_url = base_url
            await Runner.run(agent, "refund")
            assert paths[-1] == "/v1/skills/skill_test/versions/1/content"
            assert "marker1" in str(model.calls[-1].input)
            assert "private-user" not in repr(agent) and "test-only" not in str(model.calls)
            allowed = False
            with pytest.raises(UserError, match="denied"):
                await Runner.run(agent, "refund")
        assert len(paths) == 3
        default = "1"
        current = await Skill.from_openai(client, "skill_test")
        assert current.revision == "1" and current.markdown == BODY + "1"
        latest = await Skill.from_openai(client, "skill_test", version="latest")
        assert latest.revision == "2" and latest.markdown == BODY + "2"
        for version in ("3", "4", "5"):
            paths.clear()
            with pytest.raises(UserError, match="resolve|unavailable"):
                await Skill.from_openai(client, "skill_test", version=version)
            assert all("/versions/" + version in path for path in paths)
            assert len(paths) == (2 if version == "5" else 1)

        @tool(needs_approval=True)
        def confirm() -> str:
            return "confirmed"

        allowed = True
        default = "2"
        deferred = await Skill.from_openai(client, "skill_test", store=store)
        model = ScriptedModel(
            [
                [function_call("confirm", {}, call_id="ask")],
                [function_call("read_skill", {"skill_name": "status"}, call_id="read")],
                [assistant_message("done")],
            ]
        )
        agent = Agent(name="Desk", skills=[deferred], tools=[confirm], model=model)
        with store.activate():
            paused = await Runner.run(agent, "check")
            snapshot = paused.to_state().to_string()
            default = "1"
            changed = await Skill.from_openai(client, "skill_test", store=store)
            with pytest.raises(UserError, match="pinned"):
                await RunState.from_string(agent.clone(skills=[changed]), snapshot)
            paths.clear()
            explicit = await Skill.from_openai(client, "skill_test", version="2", store=store)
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
async def test_deferred_scope_collision_and_single_flight() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []
    allowed = True

    async def fetch(revision: str) -> str:
        calls.append(revision)
        started.set()
        await release.wait()
        return BODY

    store = SkillStore(tenant="returns", principal="owner", authorize=lambda *_: allowed)

    def register(target: SkillStore) -> Skill:
        return target.defer(
            name="status", description="Check refunds", origin="policy", revision="v1", fetch=fetch
        )

    lazy = register(store)
    shipping = Plugin(
        "shipping", skills=(Skill("status", description="Shipping", markdown="Shipping marker"),)
    )
    agent = Agent(
        name="Desk",
        plugins=[Plugin("returns", skills=(lazy,)), shipping],
        skills=[Skill("status", description="Delivery", markdown="Shipping")],
        experimental={"components": [Skills("compact")]},
    )
    ctx = ToolContext(context=None, tool_name="read_skill", tool_call_id="r", tool_arguments="{}")
    reader = (await agent.get_all_tools(ctx))[0]
    assert isinstance(reader, FunctionTool) and reader.name == "read_skill"
    joined = asyncio.Event()

    async def invoke(name: str) -> str:
        if started.is_set():
            joined.set()
        return await reader.on_invoke_tool(ctx, json.dumps({"skill_name": name}))

    with store.activate():
        assert "returns:status" in str(await agent.get_system_prompt(ctx))
        assert "Ambiguous" in await invoke("status")
        assert not calls
        first = asyncio.create_task(invoke("returns:status"))
        await started.wait()
        aliased = agent.clone(plugins=[shipping, Plugin("renamed", skills=(lazy,))])
        renamed = (await aliased.get_all_tools(ctx))[0]
        assert isinstance(renamed, FunctionTool)
        assert "Unknown skill" in await renamed.on_invoke_tool(
            ctx, '{"skill_name":"returns:status"}'
        )
        fresh = agent.clone(skills=[], plugins=[shipping])
        replacement = (await fresh.get_all_tools(ctx))[0]
        assert isinstance(replacement, FunctionTool)
        assert "Shipping marker" == await replacement.on_invoke_tool(ctx, '{"skill_name":"status"}')
        second = asyncio.create_task(invoke("returns:status"))
        await joined.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        assert await second == BODY and await invoke("returns:status") == BODY
        assert await renamed.on_invoke_tool(ctx, '{"skill_name":"renamed:status"}') == BODY
        assert calls == ["v1"]
        for tenant, principal in [("other", "owner"), ("returns", "visitor")]:
            other = SkillStore(tenant=tenant, principal=principal, authorize=lambda *_: True)
            register(other)
            with other.activate():
                with pytest.raises(UserError, match="denied"):
                    await agent.get_system_prompt(ctx)
        allowed = False
        assert "Refund marker" not in await invoke("returns:status")
        assert calls == ["v1"]


@pytest.mark.asyncio
async def test_late_revocation_and_failed_fetch_do_not_publish_or_change_revision() -> None:
    allowed = True
    calls = []
    store = SkillStore(tenant="one", principal="owner", authorize=lambda *_: allowed)

    async def fetch(version: str) -> str:
        nonlocal allowed
        calls.append(version)
        if len(calls) == 1:
            raise RuntimeError("secret-backend-detail")
        if len(calls) == 2:
            return BODY + "wrong"
        if len(calls) == 3:
            allowed = False
        return BODY

    skill = store.defer(
        name="status",
        description="Check refunds",
        origin="returns",
        revision="one",
        fetch=fetch,
        expected_sha256=hashlib.sha256(BODY.encode()).hexdigest(),
    )
    ctx = ToolContext(context=None, tool_name="read_skill", tool_call_id="r", tool_arguments="{}")
    agent = Agent(name="Desk", skills=[skill])
    with store.activate():
        reader = (await agent.get_all_tools(ctx))[0]
        assert isinstance(reader, FunctionTool)

        # Queue revocation behind tool dispatch and ahead of the shared acquisition task.
        def revoke() -> None:
            nonlocal allowed
            allowed = False

        queued = asyncio.create_task(reader.on_invoke_tool(ctx, '{"skill_name":"status"}'))
        asyncio.get_running_loop().call_soon(revoke)
        assert "Refund marker" not in await queued
        assert not calls
        allowed = True
        for _ in range(3):
            result = await reader.on_invoke_tool(ctx, '{"skill_name":"status"}')
            assert "secret-backend" not in result and "Refund marker" not in result
        allowed = True
        assert await reader.on_invoke_tool(ctx, '{"skill_name":"status"}') == BODY
    assert calls == ["one"] * 4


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


@pytest.mark.asyncio
async def test_lazy_handoff_checkpoint_and_reauthorization() -> None:
    calls = []
    allowed = True
    store = SkillStore(
        tenant="tenant-private", principal="principal-private", authorize=lambda *_: allowed
    )

    async def fetch(pin: str) -> str:
        calls.append(pin)
        return BODY

    @tool(needs_approval=True)
    def apply_refund() -> str:
        calls.append("action")
        return "ok"

    model = ScriptedModel(
        [
            [function_call("transfer_to_billing", {}, call_id="handoff")],
            [function_call("apply_refund", {}, call_id="approval")],
            [function_call("read_skill", {"skill_name": "status"}, call_id="read")],
            [assistant_message("ok")],
        ]
    )

    def build(pin: str) -> Agent[Any]:
        skill = store.defer(
            name="status",
            description="Check refunds",
            origin="repo-private",
            revision=pin,
            fetch=fetch,
        )
        target = Agent(name="Billing", model=model, tools=[apply_refund], skills=[skill])
        return Agent(name="Desk", model=model, handoffs=[target])

    with store.activate():
        root = build("v1")
        paused = await Runner.run(root, "help")
        snapshot = paused.to_state().to_json()
        assert snapshot["$schemaVersion"] == "1.30" and not calls
        assert "private" not in json.dumps(snapshot) and "Refund marker" not in json.dumps(snapshot)
        with pytest.raises(UserError, match="pinned"):
            await RunState.from_json(build("v2"), snapshot)
        with pytest.raises(UserError, match="schema"):
            await RunState.from_json(root, {**snapshot, "$schemaVersion": "1.26"})
        state = await RunState.from_json(build("v1"), snapshot)
        state.approve(state.get_interruptions()[0])
        allowed = False
        with pytest.raises(UserError):
            await RunState.from_json(root, snapshot)
        with pytest.raises(UserError, match="denied"):
            await Runner.run(root, state)
        assert not calls
        allowed = True
        await Runner.run(root, state)
        assert calls == ["action", "v1"] and "Refund marker" in str(model.calls[-1].input)


@pytest.mark.asyncio
async def test_sandbox_and_voice_use_same_lazy_reader() -> None:
    calls = []
    store = SkillStore(tenant="a", principal="b", authorize=lambda *_: True)

    async def fetch(pin: str) -> str:
        calls.append(pin)
        return BODY

    skill = store.defer(
        name="status", description="Check refunds", origin="returns", revision="v1", fetch=fetch
    )
    with store.activate():
        voice = ScriptedRealtimeModel(strict=False)
        agent = RealtimeAgent(name="Desk", skills=[skill])
        async with await RealtimeRunner(
            agent, model=voice, config={"async_tool_calls": False}
        ).run() as session:
            assert not calls
            await voice.emit(
                RealtimeModelToolCallEvent(
                    name="read_skill",
                    arguments='{"skill_name":"status"}',
                    call_id="voice",
                    id="item_voice",
                )
            )
            event = voice.sent_events[0]
            assert isinstance(event, RealtimeModelSendToolOutput) and event.output == BODY
            await session.update_agent(agent.clone(skills=[]))
        model = ScriptedModel(
            [
                [function_call("read_skill", {"skill_name": "status"}, call_id="read")],
                [assistant_message("ok")],
            ]
        )
        sandbox = SandboxAgent(name="Support", capabilities=[], model=model, skills=[skill])
        await Runner.run(
            sandbox, "refund", run_config=RunConfig(sandbox={"session": scripted_sandbox_session()})
        )
        assert "Refund marker" in str(model.calls[-1].input)
        assert calls == ["v1"]


def test_zip_grants_require_matching_application_client(tmp_path: Path) -> None:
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


@pytest.mark.asyncio
async def test_lazy_permissions_are_checked_after_handoff_and_on_listing() -> None:
    allowed = True

    async def fetch(pin: str) -> str:
        raise AssertionError("No body should be requested.")

    store = SkillStore(tenant="one", principal="desk", authorize=lambda *_: allowed)
    skill = store.defer(
        name="status", description="Check refunds", origin="returns", revision="rev", fetch=fetch
    )
    target = Agent(name="Billing", skills=[skill], experimental={"components": [Skills("compact")]})
    with store.activate():
        ctx = ToolContext(
            context=None, tool_name="list_skills", tool_call_id="browse", tool_arguments="{}"
        )
        listing = (await target.get_all_tools(ctx))[1]
        assert isinstance(listing, FunctionTool)
        assert "Check refunds" in await listing.on_invoke_tool(ctx, "{}")
        allowed = False
        assert "Check refunds" not in await listing.on_invoke_tool(ctx, "{}")
        model = ScriptedModel([[function_call("transfer_to_billing", {}, call_id="transfer")]])
        root = Agent(name="Desk", model=model, handoffs=[target.clone(model=model)])
        with pytest.raises(UserError, match="denied"):
            await Runner.run(root, "billing")
        assert len(model.calls) == 1


def test_stored_template_zip_does_not_count_as_outer_records() -> None:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as outer:
        outer.writestr("SKILL.md", BODY)
        outer.writestr("assets/template.zip", bundle({str(i): "" for i in range(1023)}))
    assert Skill.from_zip(stream.getvalue()).markdown == BODY


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke", [True, False])
async def test_voice_rechecks_grants_before_retry(revoke: bool) -> None:
    from agents.realtime.testing import RealtimeStep

    allowed = True
    calls = []
    store = SkillStore(tenant="a", principal="b", authorize=lambda *_: allowed)

    async def fetch(pin: str) -> str:
        calls.append(pin)
        return BODY

    skill = store.defer(
        name="status", description="Check refunds", origin="returns", revision="v1", fetch=fetch
    )
    voice = ScriptedRealtimeModel(
        [
            RealtimeStep(RealtimeModelSendToolOutput, error=RuntimeError("offline")),
            RealtimeStep(RealtimeModelSendToolOutput),
        ]
    )
    agent = RealtimeAgent(name="Desk", skills=[skill])
    event = RealtimeModelToolCallEvent(
        name="read_skill", arguments='{"skill_name":"status"}', call_id="read", id="item_read"
    )
    with store.activate():
        async with await RealtimeRunner(
            agent, model=voice, config={"async_tool_calls": False}
        ).run() as session:
            with pytest.raises(RuntimeError):
                await session.on_event(event)
            allowed = not revoke
            await session.on_event(event)
            sent = voice.sent_events[-1]
            assert isinstance(sent, RealtimeModelSendToolOutput)
            assert (sent.output == BODY) is not revoke and sent.start_response is not revoke
            assert calls == ["v1"]
            voice.assert_complete()


@pytest.mark.asyncio
async def test_voice_rechecks_access_after_concurrent_discovery() -> None:
    allowed = True
    rendered = asyncio.Event()

    def authorize(origin: str, pin: str) -> bool:
        rendered.set()
        return allowed

    store = SkillStore(tenant="a", principal="b", authorize=authorize)

    async def fetch(pin: str) -> str:
        return BODY

    skill = store.defer(
        name="status", description="Check refunds", origin="returns", revision="v1", fetch=fetch
    )
    rendered.clear()

    async def enabled(ctx: Any, agent: Any) -> bool:
        nonlocal allowed
        await rendered.wait()
        allowed = False
        return True

    @tool(is_enabled=enabled)
    def lookup() -> str:
        return "ok"

    voice = ScriptedRealtimeModel(strict=False)
    agent = RealtimeAgent(name="Desk", skills=[skill], tools=[lookup])
    with store.activate(), pytest.raises(UserError, match="denied"):
        async with await RealtimeRunner(agent, model=voice).run():
            pytest.fail("Revoked catalog sent during startup")
    assert not voice.connect_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("after_read", [False, True])
async def test_final_input_filter_can_revoke_catalog_access(
    streamed: bool, after_read: bool
) -> None:
    allowed = True
    store = SkillStore(tenant="one", principal="desk", authorize=lambda *_: allowed)

    async def fetch(pin: str) -> str:
        return BODY

    def revoke(data: Any) -> Any:
        nonlocal allowed
        assert "Check refunds" in data.model_data.instructions
        if not after_read or "Refund marker" in str(data.model_data.input):
            allowed = False
        return data.model_data

    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "status"}, call_id="one")],
            [assistant_message("unused")],
        ]
    )
    skill = store.defer(
        name="status", description="Check refunds", origin="returns", revision="rev", fetch=fetch
    )
    agent = Agent(name="Desk", model=model, skills=[skill])
    config = RunConfig(call_model_input_filter=revoke)
    with store.activate(), pytest.raises(UserError, match="denied"):
        if streamed:
            result = Runner.run_streamed(agent, "refund", run_config=config)
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, "refund", run_config=config)
    assert len(model.calls) == int(after_read)


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke", [True, False])
async def test_native_catalog_grant_after_handshake(revoke: bool) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from agents.realtime.openai_realtime import OpenAIRealtimeWebSocketModel

    # Keep native handshake, initial settings and cleanup. The scripted model skips the socket.
    connection = MagicMock()
    connection.send = AsyncMock()
    connection.close = AsyncMock()
    allowed = True

    class OfflineModel(OpenAIRealtimeWebSocketModel):
        async def _create_websocket_connection(self, **kwargs: Any) -> Any:
            nonlocal allowed
            allowed = not revoke
            return connection

    async def fetch(pin: str) -> str:
        raise AssertionError("Connecting must not read a skill.")

    store = SkillStore(tenant="one", principal="desk", authorize=lambda *_: allowed)
    skill = store.defer(
        name="status", description="Check refunds", origin="returns", revision="rev", fetch=fetch
    )
    runner = RealtimeRunner(RealtimeAgent(name="Desk", skills=[skill]), model=OfflineModel())
    with store.activate():
        session = await runner.run(model_config={"api_key": "synthetic-only"})
        if revoke:
            with pytest.raises(UserError, match="denied"):
                async with session:
                    pytest.fail("An unauthorized connection must fail closed.")
            connection.send.assert_not_awaited()
        else:
            async with session:
                assert "Check refunds" in connection.send.await_args.args[0]
    connection.close.assert_awaited_once()


@pytest.mark.parametrize(
    ("cancel_at", "delete_fails"),
    [(None, False), (None, True), ("import", True), ("create", False)],
)
async def test_openai_example_cleanup(
    cancel_at: str | None, delete_fails: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    from examples.components.openai_skills import run_demo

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
