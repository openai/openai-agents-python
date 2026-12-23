"""Exercise selection, package snapshots and authority at the Runner boundary."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI

from agents import Agent, RunConfig, Runner, RunState, UserError
from agents.components import GitSource, Plugin, Skill, Skills, SkillStore
from agents.decorators import tool
from agents.sandbox import SandboxAgent
from agents.testing import ScriptedModel, assistant_message, function_call, scripted_sandbox_session
from agents.tracing import TurnSpanData
from tests.components.test_distribution import BODY, FILES, SHA, bundle
from tests.testing_processor import fetch_ordered_spans

pytestmark = pytest.mark.asyncio


async def checkpoint(skill: Skill, *, choose: bool = False) -> tuple[Agent[Any], str]:
    @tool(needs_approval=True)
    def charge() -> str:
        raise AssertionError("A restored approval must never dispatch during validation.")

    agent = Agent(
        name="Review",
        skills=[skill],
        model=ScriptedModel([[function_call("charge", {}, call_id="charge")]]),
        tools=[charge],
    )
    if choose:
        agent = agent.clone(experimental={"components": [Skills(selected_skills=[skill.name])]})
    return agent, (await Runner.run(agent, "Refund USD 30")).to_state().to_string()


async def test_identical_documents_do_not_authorize_a_source_switch() -> None:
    async def resolve(ref: str) -> str:
        return SHA

    async def fetch(sha: str, path: str) -> bytes:
        return bundle(FILES if "plugin" in path else {"SKILL.md": BODY})

    async def load(origin: str, path: str) -> Skill:
        source = GitSource(resolve=resolve, fetch=fetch, origin=origin)
        if "plugin" in path:
            return (await Plugin.from_git(source, ref="main", subpath=path)).skills[0]
        return await Skill.from_git(source, ref="main", subpath=path)

    for path in ("packages/private", "plugin/private"):
        original = await load("private-repo", path)
        agent, saved = await checkpoint(original)
        assert "private" not in saved
        await RunState.from_string(agent.clone(skills=[await load("private-repo", path)]), saved)
        for changed in (await load("other", path), await load("private-repo", path + "2")):
            assert changed.sha256 == original.sha256 and changed.revision == original.revision
            with pytest.raises(UserError, match="pinned"):
                await RunState.from_string(agent.clone(skills=[changed]), saved)

    def serve(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("content"):
            return httpx2.Response(200, content=bundle({"SKILL.md": BODY}))
        return httpx2.Response(
            200,
            json={
                "object": "skill.version",
                "id": "v1",
                "skill_id": request.url.path.split("/")[-3],
                "version": "1",
                "created_at": 1,
                "name": "status",
                "description": "Check refunds",
            },
        )

    async with AsyncOpenAI(
        api_key="test",
        max_retries=0,
        base_url="https://mock.invalid/v1/",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(serve)),
    ) as client:
        for store in (
            None,
            SkillStore(tenant="tenant", principal="user", authorize=lambda *_: True),
        ):
            a, b = [
                await Skill.from_openai(client, key, version="1", store=store)
                for key in ("skill_A", "skill_B")
            ]
            from contextlib import nullcontext

            with store.activate() if store else nullcontext():
                agent, saved = await checkpoint(a)
                with pytest.raises(UserError, match="pinned"):
                    await RunState.from_string(agent.clone(skills=[b]), saved)


@pytest.mark.parametrize("sandbox", [False, True])
async def test_trusted_selection_is_local_to_the_clone(sandbox: bool) -> None:
    skill = replace(Skill.from_markdown(BODY), manual_only=True)
    names = ["returns:status", "status"]
    loader = Skills(selected_skills=names)
    names.clear()
    model = ScriptedModel(
        [
            [assistant_message("skip")],
            [function_call("transfer_to_next", {}, call_id="move")],
            [assistant_message("done")],
        ]
    )
    target = Agent(name="Next", model=model)
    base = SandboxAgent(name="Desk", capabilities=[]) if sandbox else Agent(name="Desk")
    base = base.clone(model=model, plugins=[Plugin("returns", skills=(skill,))], handoffs=[target])

    def config() -> RunConfig:
        return RunConfig(
            sandbox={"session": scripted_sandbox_session()} if sandbox else None,
            trace_include_sensitive_data=True,
        )

    await Runner.run(base, "Quote returns:status", run_config=config())
    assert "status" not in str(model.calls[0].system_instructions) and not model.calls[0].tools
    await Runner.run(base.clone(experimental={"components": [loader]}), "help", run_config=config())
    assert str(model.calls[1].system_instructions).count("Refund marker") == 1
    assert not model.calls[1].tools
    assert "Refund marker" not in str(model.calls[2])
    assert deliveries() == [{"instructions": ["returns:status"]}]
    for candidate in (base.clone(plugins=[]), base.clone(skills=[skill])):
        with pytest.raises(UserError):
            candidate.clone(experimental={"components": [loader]})
    assert len(model.calls) == 3


async def test_deferred_choice_and_revoked_sibling() -> None:
    allowed = {"a", "b"}
    fetched = []
    store = SkillStore(
        tenant="tenant", principal="principal", authorize=lambda origin, _: origin in allowed
    )

    async def fetch(pin: str) -> str:
        fetched.append(pin)
        return BODY

    def entry(label: str) -> Skill:
        return store.defer(
            name="status",
            description="Check refunds",
            origin=label,
            source=label,
            revision=label,
            fetch=fetch,
        )

    a, b = entry("a"), entry("b")
    with store.activate():
        agent, saved = await checkpoint(a, choose=True)
        assert fetched == ["a"]
        with pytest.raises(UserError, match="pinned"):
            await RunState.from_string(agent.clone(experimental=None), saved)
        await RunState.from_string(agent, saved)
        model = ScriptedModel([[assistant_message("done")]])
        allowed.remove("b")
        both = agent.clone(
            skills=[a, b],
            model=model,
            experimental={"components": [Skills(selected_skills=["a:status"])]},
        )
        with pytest.raises(UserError, match="denied"):
            await Runner.run(both, "check")
        assert not model.calls
        await Runner.run(both.clone(skills=[a]), "check")
        assert "Refund marker" in str(model.calls[0].system_instructions)
        allowed.clear()
        with pytest.raises(UserError, match="denied"):
            await RunState.from_string(agent, saved)
        assert fetched == ["a"]


@pytest.mark.parametrize("kind", ["directory", "plugin", "zip", "deferred"])
async def test_reader_uses_exact_frozen_package(tmp_path: Path, kind: str) -> None:
    files = {
        "references/rules.txt": b"a" * 4096 + b"end",
        "assets/card.bin": b"\xff\x00",
        "scripts/show.py": b"raise AssertionError()",
    }
    store = SkillStore(tenant="tenant", principal="user", authorize=lambda *_: True)

    async def fetch(pin: str) -> str:
        return BODY

    if kind == "deferred":
        skill = store.defer(
            name="status",
            description="Check refunds",
            origin="vendor",
            revision="1",
            fetch=fetch,
            resources=files,
        )
        base = Agent(name="Desk", skills=[skill])
    elif kind == "zip":
        plugin = Plugin.from_zip(
            bundle({**FILES, **{"skills/status/" + k: v for k, v in files.items()}}),
            allow_resources=True,
        )
        skill = plugin.skills[0]
        base = Agent(name="Desk", plugins=[plugin])
    else:
        path = tmp_path / "skills/status"
        for name, body in files.items():
            file = path / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(body)
        (path / "SKILL.md").write_text(BODY)
        (tmp_path / "plugin.json").write_text(FILES["plugin.json"])
        if kind == "plugin":
            plugin = Plugin.from_directory(tmp_path, allow_resources=True)
            skill = plugin.skills[0]
            base = Agent(name="Desk", plugins=[plugin])
        else:
            skill = Skill.from_directory(path, allow_resources=True)
            base = Agent(name="Desk", skills=[skill])
        (path / "references/rules.txt").write_text("changed")
        (path / "scripts/link").symlink_to(tmp_path / "plugin.json")
        with pytest.raises(UserError):
            Skill.from_directory(path, allow_resources=True)

    with store.activate():
        assert skill.resource_bytes("assets/card.bin") == b"\xff\x00"
        first = ScriptedModel(
            [
                [function_call("read_skill", {"skill_name": "status"}, call_id="read")],
                [assistant_message("ok")],
            ]
        )
        await Runner.run(base.clone(model=first), "help")
        assert [t.name for t in first.calls[0].tools] == ["read_skill", "read_skill_resource"]
        item: Any = first.calls[-1].input[-1]
        assert "skill_name status" in item["output"] and skill._pin not in item["output"]

        def read(path: str, n: int, offset: int = 0, package: str = "status") -> Any:
            return [
                function_call(
                    "read_skill_resource",
                    {"skill_name": package, "path": path, "offset": offset},
                    call_id=f"file{n}",
                )
            ]

        model = ScriptedModel(
            [
                [function_call("read_skill", {"skill_name": "status"}, call_id="body")],
                read("", 1),
                read("references/rules.txt", 2),
                read("references/rules.txt", 3, 4096),
                read("scripts/show.py", 4),
                read("assets/card.bin", 5),
                read("../SKILL.md", 6),
                read("references/rules.txt", 7, package="old"),
                [assistant_message("ok")],
            ]
        )
        await Runner.run(base.clone(model=model), "read")
        out = [call.input[-1]["output"] for call in model.calls[2:]]
        assert json.loads(out[0])["paths"] == ["references/rules.txt", "scripts/show.py"]
        assert json.loads(out[1]) == {"text": "a" * 4096, "next_offset": 4096}
        assert json.loads(out[2]) == {"text": "end", "next_offset": None}
        assert json.loads(out[3])["text"] == "raise AssertionError()"
        assert out[4] == out[5] == "Resource unavailable." and "Unknown package" in out[6]


async def test_read_diagnostics_do_not_contain_the_document() -> None:
    store = SkillStore(tenant="tenant", principal="user", authorize=lambda *_: True)

    async def fetch(pin: str) -> str:
        return BODY

    with store.activate():
        skill = store.defer(
            name="status", description="Check refunds", origin="private", revision="1", fetch=fetch
        )
        model = ScriptedModel(
            [
                [function_call("read_skill", {"skill_name": n}, call_id=str(i))]
                for i, n in enumerate(("unknown", "status", "status"))
            ]
            + [[assistant_message("ok")]]
        )
        agent = Agent(
            name="Desk",
            skills=[skill],
            model=model,
            experimental={"components": [Skills(diagnostics=True)]},
        )
        await Runner.run(agent, "check", run_config=RunConfig(trace_include_sensitive_data=False))
        data = [
            s.span_data.data
            for s in fetch_ordered_spans()
            if getattr(s.span_data, "name", "") == "skill_read"
        ]
        assert [d["status"] for d in data] == [
            "request",
            "unknown",
            "request",
            "fetch",
            "result",
            "request",
            "cache_hit",
            "result",
        ]
        assert data[-1]["characters"] == len(BODY)
        assert deliveries() == [{"read_skill": [None]}, {"read_skill": [None]}]
        assert "Refund marker" not in str(data) and "private" not in str(data)
        assert "Refund marker" in str(model.calls[2].input)


@pytest.mark.parametrize("filtered", [True, False])
async def test_read_is_distinct_from_delivery_when_tracing_is_disabled(filtered: bool) -> None:
    from agents import RunHooks

    observed = []

    class Delivery(RunHooks):
        async def on_llm_start(
            self, context: Any, agent: Any, system_prompt: Any, input_items: Any
        ) -> None:
            observed.extend(
                i["call_id"] for i in input_items if i.get("type") == "function_call_output"
            )

    def prepare(data: Any) -> Any:
        if filtered:
            data.model_data.input = [
                item for item in data.model_data.input if item.get("call_id") != "attempt"
            ]
        return data.model_data

    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "status"}, call_id="attempt")],
            [assistant_message("done")],
        ]
    )
    agent = Agent(
        name="Desk",
        skills=[Skill.from_markdown(BODY)],
        model=model,
        experimental={"components": [Skills(diagnostics=True)]},
    )
    result = await Runner.run(
        agent,
        "help",
        hooks=Delivery(),
        run_config=RunConfig(tracing_disabled=True, call_model_input_filter=prepare),
    )
    assert "Refund marker" in str(result.to_input_list())
    assert observed == ([] if filtered else ["attempt"])
    assert ("Refund marker" in str(model.calls[1].input)) == (not filtered)
    assert not deliveries()
    assert not any(getattr(s.span_data, "name", "") == "skill_read" for s in fetch_ordered_spans())


@pytest.mark.parametrize("streamed", [False, True])
async def test_disabled_resume_tracing_masks_denied_read(streamed: bool) -> None:
    from agents import trace

    allowed = True
    store = SkillStore(tenant="demo", principal="a", authorize=lambda *_: allowed)

    async def fetch(revision: str) -> str:
        raise AssertionError("A revoked resume must stop before fetching.")

    with store.activate():
        entry = store.defer(
            name="status", description="Check refunds", origin="demo", revision="1", fetch=fetch
        )
        original, saved = await checkpoint(entry)
        agent = original.clone(experimental={"components": [Skills(diagnostics=True)]})
        state = await RunState.from_string(agent, saved)
        allowed = False
        config = RunConfig(tracing_disabled=True)
        with trace("caller"), pytest.raises(UserError, match="denied"):
            if streamed:
                result = Runner.run_streamed(agent, state, run_config=config)
                async for _ in result.stream_events():
                    pass
            else:
                await Runner.run(agent, state, run_config=config)
    assert not any(getattr(s.span_data, "name", "") == "skill_read" for s in fetch_ordered_spans())


def turns() -> list[dict[str, Any]]:
    spans = fetch_ordered_spans()
    assert not any(getattr(span.span_data, "name", "") == "skill_delivery" for span in spans)
    return [
        span.span_data.export()["data"]
        for span in spans
        if isinstance(span.span_data, TurnSpanData)
    ]


def deliveries() -> list[dict[str, list[str | None]]]:
    return [turn["skills"] for turn in turns() if "skills" in turn]


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("filtered", [False, True])
async def test_trace_only_skills_present_at_dispatch(streamed: bool, filtered: bool) -> None:
    def prepare(data: Any) -> Any:
        if filtered:
            data.model_data.instructions = "Replacement instructions"
            for item in data.model_data.input:
                if item.get("type") == "function_call_output":
                    item["output"] = "Replacement output"
        return data.model_data

    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "support:status"}, call_id="read")],
            [assistant_message("done")],
        ]
    )
    policy = Skill.from_markdown(BODY)
    agent = Agent(
        name="Desk",
        model=model,
        skills=[policy],
        plugins=[Plugin("support", skills=(policy,))],
        experimental={"components": [Skills(selected_skills=["standalone:status"])]},
    )
    config = RunConfig(call_model_input_filter=prepare, trace_include_sensitive_data=True)
    if streamed:
        async for _ in Runner.run_streamed(agent, "check", run_config=config).stream_events():
            pass
    else:
        await Runner.run(agent, "check", run_config=config)

    assert not any(
        getattr(s.span_data, "name", "") == "component_resolution" for s in fetch_ordered_spans()
    )
    assert ("Refund marker" in str(model.calls[0].system_instructions)) is not filtered
    assert ("Refund marker" in str(model.calls[1].input)) is not filtered
    selected = {"instructions": ["standalone:status"]}
    assert [turn.get("skills") for turn in turns()] == (
        [None, None] if filtered else [selected, {**selected, "read_skill": ["support:status"]}]
    )
    if filtered:
        assert not deliveries()


@pytest.mark.parametrize("replaced", [False, True])
async def test_first_delivery_after_structuring_a_tool_result(replaced: bool) -> None:
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "status"}, call_id="read")],
            [function_call("read_skill", {"skill_name": "missing"}, call_id="unknown")],
            [assistant_message("done")],
        ]
    )

    def prepare(data: Any) -> Any:
        # Only the second request uses structured output. The third replays the original text.
        if len(model.calls) == 1:
            for item in data.model_data.input:
                if item.get("type") == "function_call_output":
                    text = "Replacement" if replaced else item["output"]
                    item["output"] = [{"type": "input_text", "text": text}]
        return data.model_data

    agent = Agent(name="Desk", model=model, skills=[Skill.from_markdown(BODY)])
    await Runner.run(agent, "check", run_config=RunConfig(call_model_input_filter=prepare))
    assert ("Refund marker" in str(model.calls[1].input)) is not replaced
    assert "Refund marker" in str(model.calls[2].input)
    assert [turn["turn"] for turn in turns() if "skills" in turn] == [3 if replaced else 2]


async def test_stopped_reader_does_not_report_delivery() -> None:
    model = ScriptedModel([[function_call("read_skill", {"skill_name": "status"}, call_id="read")]])
    with pytest.warns(UserWarning, match="stop_on_first_tool"):
        agent = Agent(
            name="Desk",
            skills=[Skill.from_markdown(BODY)],
            model=model,
            tool_use_behavior="stop_on_first_tool",
        )
    assert (await Runner.run(agent, "check")).final_output == BODY
    assert not deliveries()


async def test_nested_runs_do_not_consume_each_others_reads() -> None:
    from agents import RunHooks

    def desk(source: str) -> Agent[Any]:
        return Agent(
            name=source,
            skills=[Skill.from_markdown(BODY, source=source)],
            model=ScriptedModel(
                [
                    [function_call("read_skill", {"skill_name": "status"}, call_id="same")],
                    [assistant_message("done")],
                ]
            ),
        )

    config = RunConfig(trace_include_sensitive_data=True)

    class Nested(RunHooks):
        async def on_tool_end(self, context: Any, agent: Any, tool: Any, result: object) -> None:
            # Finish the inner read while the outer tool result still awaits dispatch.
            await Runner.run(desk("inner"), "check", run_config=config)

    await Runner.run(desk("outer"), "check", hooks=Nested(), run_config=config)
    assert deliveries() == [
        {"read_skill": ["inner:status"]},
        {"read_skill": ["outer:status"]},
    ]


@pytest.mark.parametrize("include_turns", [True, False])
async def test_turn_skill_names_are_redacted_without_hiding_the_routes(include_turns: bool) -> None:
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "support:status"}, call_id="read")],
            [assistant_message("ok")],
        ]
    )
    policy = Skill.from_markdown(BODY)
    agent = Agent(
        name="Desk",
        model=model,
        skills=[policy],
        plugins=[Plugin("support", skills=(policy,))],
        experimental={"components": [Skills(selected_skills=["standalone:status"])]},
    )
    config = RunConfig(
        tracing={"include_task_and_turn_spans": include_turns}, trace_include_sensitive_data=False
    )
    await Runner.run(agent, "help", run_config=config)
    assert "Refund marker" in str(model.calls[1].input)
    if include_turns:
        assert deliveries() == [
            {"instructions": [None]},
            {"instructions": [None], "read_skill": [None]},
        ]
    else:
        assert not turns()
