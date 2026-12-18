"""Check that a workspace outlives the tools and provider I/O scheduled by the SDK."""

from __future__ import annotations

import asyncio
import io
import sys
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import pytest

from agents import (
    Agent,
    GuardrailFunctionOutput,
    InputGuardrail,
    InputGuardrailTripwireTriggered,
    RunConfig,
    Runner,
    RunResult,
    handoff,
)
from agents.decorators import tool
from agents.run_internal.run_cancellation import _run_with_cancellation
from agents.sandbox import Manifest, SandboxAgent, SandboxRunConfig
from agents.sandbox.capabilities import Skills
from agents.sandbox.entries import Dir
from agents.sandbox.entries.artifacts import File
from agents.sandbox.files import EntryKind, FileEntry
from agents.sandbox.manifest import Environment, EnvValue
from agents.sandbox.session import SandboxSession
from agents.sandbox.session.base_sandbox_session import BaseSandboxSession
from agents.sandbox.types import Permissions
from agents.testing import (
    SandboxCall,
    ScriptedModel,
    assistant_message,
    function_call,
    scripted_sandbox_session,
)
from tests.sandbox._runtime_fakes import _FakeClient, _FakeSession, _sandbox_run_config
from tests.utils.run_cancellation import assert_still_waiting, start_in_handoff


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [True, False], ids=["listing", "manifest"])
async def test_stopped_skill_discovery_closes_its_file_and_skips_the_next(listed: bool) -> None:
    reading = asyncio.Event()
    handle = io.BytesIO(b"# First skill")

    async def finish_read(call: SandboxCall) -> io.BytesIO:
        reading.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.Event().wait()
        return handle

    names = ("first", "second")
    files = Dir(children={Path("SKILL.md"): File(content=b"# Skill")})
    skills = Skills(from_=Dir(children={Path(name): files for name in names}))
    directories = [
        FileEntry(
            path=name,
            permissions=Permissions(directory=True),
            owner="user",
            group="users",
            size=0,
            kind=EntryKind.DIRECTORY,
        )
        for name in names
    ]
    model = ScriptedModel([])
    worker = SandboxAgent(name="reader", model=model, capabilities=[skills])
    session = scripted_sandbox_session(
        [
            {"method": "ls", "result": directories if listed else []},
            {"method": "read", "responder": finish_read},
        ],
        manifest=skills.process_manifest(Manifest()),
    )
    config = RunConfig(sandbox=SandboxRunConfig(session=session))
    await session.start()
    try:
        task = asyncio.create_task(
            _run_with_cancellation(lambda: Runner.run(worker, "go", run_config=config))
        )
        try:
            await asyncio.wait_for(reading.wait(), 3)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        assert handle.closed
        assert [call.method for call in session.calls] == ["ls", "read"]
        assert not model.calls
    finally:
        await session.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True], ids=["ordinary", "opt-in"])
async def test_cancelled_future_cancels_sync_tool(scoped: bool) -> None:
    @tool(failure_error_function=None)
    def read_result() -> str:
        pending: Future[str] = Future()
        pending.cancel()
        return pending.result()

    call = function_call("read_result", {}, call_id="read")
    agent = Agent(name="reader", model=ScriptedModel([[call]]), tools=[read_result])
    with pytest.raises(asyncio.CancelledError):
        if scoped:
            await _run_with_cancellation(lambda: Runner.run(agent, "go"))
        else:
            await Runner.run(agent, "go")


@pytest.mark.asyncio
async def test_sync_tool_forwards_iterator_exhaustion_to_formatter() -> None:
    def explain(ctx: Any, error: Exception) -> str:
        assert isinstance(error, RuntimeError) and isinstance(error.__cause__, StopIteration)
        return str(error)

    @tool(failure_error_function=explain)
    def consume() -> str:
        rows: list[str] = []
        return next(iter(rows))

    call = function_call("consume", {}, call_id="read")
    agent = Agent(
        name="reader",
        model=ScriptedModel([[call]]),
        tools=[consume],
        tool_use_behavior="stop_on_first_tool",
    )
    result = await asyncio.wait_for(_run_with_cancellation(lambda: Runner.run(agent, "go")), 3)
    # Match the asyncio diagnostic on loops that support transporting this failure.
    assert result.final_output == (
        "StopIteration interacts badly with generators and cannot be raised into a Future"
    )


@pytest.mark.asyncio
async def test_started_sync_tool_finishes_before_delete() -> None:
    started, stopped = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    request: ContextVar[str] = ContextVar("request")
    writes: list[tuple[str, int]] = []
    client = _FakeClient(_FakeSession(Manifest()))

    @tool(failure_error_function=None)
    def save() -> None:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        writes.append((request.get(), client.delete_calls))
        raise OSError("acknowledgement lost")

    @tool
    async def read() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    model = ScriptedModel([[function_call(t.name, {}, call_id=t.name) for t in (read, save)]])
    agent = SandboxAgent(name="worker", model=model, tools=[read, save])
    token = request.set("first")
    config = _sandbox_run_config(client)
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, "go", run_config=config))
    )
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        await asyncio.wait_for(stopped.wait(), 3)
        task.cancel()
        await assert_still_waiting(task)
        assert client.delete_calls == 0
    finally:
        request.reset(token)
        task.cancel()
        release.set()
        (error,) = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    assert isinstance(error, asyncio.CancelledError)
    assert writes == [("first", 0)]
    assert client.delete_calls == 1


def _occupy_default_executor(release: threading.Event) -> asyncio.Event:
    # An isolated loop with one occupied thread separates submission from callback entry.
    submitted = asyncio.Event()

    class Pool(ThreadPoolExecutor):
        def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Future[Any]:
            future = super().submit(fn, *args, **kwargs)
            submitted.set()
            return future

    pool = Pool(max_workers=1)
    asyncio.get_running_loop().set_default_executor(pool)
    pool.submit(release.wait, 5)
    submitted.clear()
    return submitted


def test_queued_sync_tool_is_withdrawn_without_waiting_for_the_pool() -> None:
    release = threading.Event()
    writes: list[str] = []

    @tool
    def save(value: str) -> str:
        writes.append(value)
        return "saved"

    async def check() -> None:
        submitted = _occupy_default_executor(release)
        model = ScriptedModel(
            [
                [function_call("save", {"value": "old"}, call_id="old")],
                [function_call("save", {"value": "new"}, call_id="new")],
                [assistant_message("ok")],
            ]
        )
        worker = Agent(name="writer", tools=[save], model=model)
        task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(worker, "old")))
        try:
            await asyncio.wait_for(submitted.wait(), 3)
            task.cancel()
            done, _ = await asyncio.wait((task,), timeout=3)
            assert done and task.cancelled()
        finally:
            release.set()
            task.cancel()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)

        result = await _run_with_cancellation(lambda: Runner.run(worker, "new"))
        assert result.final_output == "ok"
        assert writes == ["new"]

    asyncio.run(check())


def test_queued_sync_tool_checks_the_enclosing_verdict_when_the_thread_starts() -> None:
    async def check() -> None:
        release = threading.Event()
        submitted = _occupy_default_executor(release)
        checking, finished = asyncio.Event(), asyncio.Event()
        effects: list[str] = []

        @tool
        def pay() -> str:
            effects.append("paid")
            return "receipt"

        child = Agent(
            name="child",
            model=ScriptedModel([[function_call("pay", {}, call_id=c)] for c in ("old", "new")]),
            tools=[pay],
            tool_use_behavior="stop_on_first_tool",
        )

        async def delegate(context: object) -> None:
            try:
                await Runner.run(child, "old")
            finally:
                effects.append("returned")
                finished.set()

        async def reject(*args: Any) -> GuardrailFunctionOutput:
            await checking.wait()
            await submitted.wait()
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

        async def peer(*args: Any) -> GuardrailFunctionOutput:
            checking.set()
            try:
                await asyncio.Event().wait()
            finally:
                # Keep the coordinator in guardrail cleanup until the queued call settles.
                effects.append("rejected")
                release.set()
                await asyncio.wait_for(finished.wait(), 3)
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

        veto = InputGuardrail(guardrail_function=reject)
        target = Agent(name="next", model=ScriptedModel([[assistant_message("ok")]]))
        route = handoff(target, on_handoff=delegate)
        parent = Agent(
            name="parent",
            model=ScriptedModel([[function_call(route.tool_name, {}, call_id="route")]]),
            handoffs=[route],
            input_guardrails=[veto, InputGuardrail(guardrail_function=peer)],
        )
        try:
            with pytest.raises(InputGuardrailTripwireTriggered) as caught:
                await _run_with_cancellation(lambda: Runner.run(parent, "go"))
            assert caught.value.guardrail_result.guardrail is veto
            assert effects == ["rejected", "returned"]
        finally:
            release.set()

        result = await _run_with_cancellation(lambda: Runner.run(child, "new"))
        assert result.final_output == "receipt"
        assert effects == ["rejected", "returned", "paid"]

    asyncio.run(asyncio.wait_for(check(), 4))


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Requires the filesystem sandbox fixture.")
@pytest.mark.parametrize("scoped", [False, True], ids=["ordinary", "opt-in"])
async def test_stop_during_image_read(scoped: bool) -> None:
    from agents.sandbox.capabilities import Filesystem
    from tests.sandbox._filesystem_test_session import (
        FilesystemTestSandboxClient,
        FilesystemTestSandboxSession,
    )
    from tests.sandbox.test_view_image_content_validation import _PNG_BYTES

    reading, closing, closed, release = (asyncio.Event() for _ in range(4))
    files: list[Path] = []
    present_at_close: list[bool] = []

    class Session(FilesystemTestSandboxSession):
        async def start(self) -> None:
            await super().start()
            icon = Path(self.state.manifest.root, "icon.png")
            icon.write_bytes(_PNG_BYTES)
            files.append(icon)

        async def read(self, path: Path, **kwargs: Any) -> io.IOBase:
            if path.name != "icon.png":
                return await super().read(path, **kwargs)
            # Check the actual image file while releasing the read after cancellation.
            try:
                reading.set()
                await release.wait()
                return await super().read(path, **kwargs)
            finally:
                closing.set()
                await release.wait()
                present_at_close.append(files[0].is_file())
                closed.set()

    class Client(FilesystemTestSandboxClient):
        session_class = Session

    agent = SandboxAgent(
        name="viewer",
        model=ScriptedModel([[function_call("view_image", {"path": "icon.png"}, call_id="read")]]),
        capabilities=[Filesystem()],
    )

    async def run() -> RunResult:
        config = RunConfig(sandbox=SandboxRunConfig(client=Client()))
        return await Runner.run(agent, "go", run_config=config)

    task = asyncio.create_task(_run_with_cancellation(run) if scoped else run())
    try:
        await asyncio.wait_for(reading.wait(), 3)
        (image,) = files
        assert image.is_file()
        task.cancel()
        await asyncio.wait_for(closing.wait(), 3)
        if scoped:
            task.cancel()
            await assert_still_waiting(task)
        else:
            done, _ = await asyncio.wait((task,), timeout=3)
            assert done and not image.exists()
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
        if closing.is_set():
            await asyncio.wait_for(closed.wait(), 3)
        if not task.cancelled():
            task.result()
    assert task.cancelled()
    assert present_at_close == [scoped]
    assert not image.parent.exists()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Requires the filesystem sandbox fixture.")
@pytest.mark.parametrize("stage", ["manifest", "environment", "layout", "artifacts"])
@pytest.mark.parametrize("nested", [False, True], ids=["cancel-root", "upload-error-in-handoff"])
async def test_provider_releases_upload_before_workspace_deletion(stage: str, nested: bool) -> None:
    from tests.sandbox._filesystem_test_session import (
        FilesystemTestSandboxClient,
        FilesystemTestSandboxSession,
    )
    from tests.sandbox.test_memory import _memory_config, _phase_one_message

    # The provider needs a real workspace while it acknowledges a cancelled upload.
    pending = asyncio.Event()
    both_started, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    outcomes: list[str] = []
    names = ("raw_memories", "rollout_summaries")

    class Session(FilesystemTestSandboxSession):
        async def start(self) -> None:
            await super().start()
            if stage == "environment":
                transfer = self.transfer

                class Lookup(EnvValue):
                    name: str

                    async def resolve(self) -> str:
                        await transfer(self.name)
                        return "value"

                await Environment(value={n: Lookup(name=n) for n in names}).resolve()
            await self.apply_manifest()

        async def transfer(self, name: str) -> None:
            if name == "raw_memories":
                await pending.wait()
                both_started.set()
                if nested:
                    raise OSError("upload failed")
                await release.wait()
            if name == "rollout_summaries":
                pending.set()
                try:
                    await release.wait()
                finally:
                    closing.set()
                    await release.wait()
                    if Path(self.state.manifest.root).exists():
                        outcomes.append("upload closed")

        async def mkdir(self, path: Path | str, **kwargs: Any) -> None:
            if stage == "layout":
                await self.transfer(Path(path).name)
            await super().mkdir(path, **kwargs)

        async def write(self, path: Path, data: io.IOBase, **kwargs: Any) -> None:
            if stage == "manifest":
                await self.transfer(path.name)
            if stage == "artifacts":
                await self.transfer(path.parent.name)
            await super().write(path, data, **kwargs)

    class Client(FilesystemTestSandboxClient):
        session_class = Session

        async def delete(self, session: SandboxSession) -> SandboxSession:
            outcomes.append("delete")
            return await super().delete(session)

    memory = _memory_config(
        phase_one_model=ScriptedModel([[_phase_one_message()]]),
        phase_two_model=ScriptedModel([[assistant_message("done")]]),
    )
    manifest = Manifest(entries={name: File(content=b"upload") for name in names})
    worker = SandboxAgent(
        name="worker",
        model=ScriptedModel([[assistant_message("done")]]),
        default_manifest=manifest if stage == "manifest" else None,
        capabilities=[memory] if stage in ("layout", "artifacts") else [],
    )
    config = RunConfig(sandbox=SandboxRunConfig(client=Client()))

    async def run() -> RunResult:
        return await Runner.run(worker, "go", run_config=config)

    task = (
        start_in_handoff(worker, run)
        if nested
        else asyncio.create_task(_run_with_cancellation(run))
    )
    try:
        await asyncio.wait_for(both_started.wait(), 3)
        if not nested:
            task.cancel()
        await asyncio.wait_for(closing.wait(), 3)
        # Deliver two stops on separate turns while the provider is still closing.
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
        (result,) = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    assert isinstance(result, asyncio.CancelledError)
    assert outcomes == ["upload closed", "delete"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True], ids=["ordinary", "opt-in"])
@pytest.mark.parametrize("first", ["cancelled", "failed"])
async def test_startup_reports_failed_write_when_another_is_cancelled(
    first: str, scoped: bool
) -> None:
    # The provider double controls which of two concurrent uploads finishes first.
    first_ready, release = asyncio.Event(), asyncio.Event()
    failure = OSError("upload failed")
    second = "failed" if first == "cancelled" else "cancelled"
    events: list[str] = []

    class Session(_FakeSession):
        async def start(self) -> None:
            await BaseSandboxSession.start(self)

        async def _ensure_runtime_helpers(self) -> None:
            pass

        async def mkdir(self, path: Path | str, **kwargs: Any) -> None:
            pass

        async def write(self, path: Path, data: io.IOBase, **kwargs: Any) -> None:
            if path.name == first:
                first_ready.set()
            else:
                await first_ready.wait()
                asyncio.get_running_loop().call_soon(release.set)
            await release.wait()
            events.append(path.name)
            if path.name == "failed":
                raise failure
            response = asyncio.get_running_loop().create_future()
            response.cancel()
            await response

        async def _after_start_failed(self) -> None:
            events.append("start failed")

    class Client(_FakeClient):
        async def delete(self, session: SandboxSession) -> SandboxSession:
            events.append("delete")
            return await super().delete(session)

    manifest = Manifest(entries={name: File(content=b"upload") for name in (first, second)})
    config = _sandbox_run_config(Client(Session(manifest)))
    worker = SandboxAgent(name="worker", model=ScriptedModel([]), default_manifest=manifest)

    async def run() -> RunResult:
        return await Runner.run(worker, "go", run_config=config)

    with pytest.raises(OSError) as exc:
        await asyncio.wait_for(_run_with_cancellation(run) if scoped else run(), 3)

    assert exc.value is failure
    assert events == [first, second, "start failed", "delete"]
