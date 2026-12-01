import asyncio
import multiprocessing
from concurrent.futures import ProcessPoolExecutor

import pytest

from agents.models._codex_session.agent import Agent
from agents.models._codex_session.errors import RunError
from agents.models._codex_session.session import Session
from agents.models._codex_session.sqlite import SQLiteSessionStorage
from agents.models._codex_session.store import InMemorySessionStorage, SessionNotFound
from tests.fixtures.codex_session._model import DIRECT_MODEL


def test_resume_empty_session_then_hand_off_between_storage_and_state(mock_model):
    mock_model.reply("Alfama.")
    mock_model.reply("Hotel A.")
    mock_model.reply("Booked.")
    agent = Agent(model=DIRECT_MODEL)
    storage = InMemorySessionStorage()

    async def chat():
        with pytest.raises(SessionNotFound):
            async with agent.session(storage=storage, session_id="missing"):
                pytest.fail("Opened a missing session")
        async with agent.session(storage=storage) as original:
            key = original.id
            first = await agent.run("Pick a neighborhood.", storage=storage, session_id=key)
            with pytest.raises(RunError) as error:
                await original.run("Stale request")
            assert error.value.code == "session_changed"
        second = await agent.run("Find a hotel there.", state=first.state)
        assert second.session_id == first.session_id == key
        third = await agent.run("Book it.", storage=storage, state=second.state)
        assert third.session_id != key
        assert third.state.thread_id == first.state.thread_id

    asyncio.run(chat())
    assert "Alfama." in str(mock_model.requests[1]["input"])
    assert "Hotel A." in str(mock_model.requests[2]["input"])


def _follow_up(database, key):
    try:

        async def run():
            storage = SQLiteSessionStorage(database)
            session = (
                Session.resume(key, storage=storage)
                if key
                else Agent(model=DIRECT_MODEL).session(storage=storage)
            )
            async with session:
                return (await session.run("Find a hotel there.")).session_id

        return asyncio.run(run())
    except RunError as error:
        return error.code


def test_sqlite_resumes_in_another_process(mock_model, tmp_path):
    mock_model.reply("Alfama.")
    mock_model.reply("Independent.")
    mock_model.reply("Hotel A.")
    database = tmp_path / "sessions.db"

    async def chat(pool):
        storage = SQLiteSessionStorage(database)
        agent = Agent(model=DIRECT_MODEL, instructions="Prefer waterfront hotels.")
        first = await agent.run("Pick a neighborhood.", storage=storage, environment=None)

        async def follow_up(key):
            return await asyncio.get_running_loop().run_in_executor(pool, _follow_up, database, key)

        async def failed_update():
            async with storage.lock(first.session_id) as record:
                assert record.state is not None
                record.state.clear()
                assert await follow_up(first.session_id) == "conversation_busy"
                assert (await follow_up(None)).startswith("sess_")
                raise ValueError("rollback")

        with pytest.raises(ValueError, match="rollback"):
            await failed_update()
        assert await follow_up(first.session_id) == first.session_id

    with ProcessPoolExecutor(
        max_workers=1, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        asyncio.run(asyncio.wait_for(chat(pool), timeout=30))
    assert "Alfama." not in str(mock_model.requests[1]["input"])
    assert "Alfama." in str(mock_model.requests[2]["input"])
    assert "Prefer waterfront hotels." in str(mock_model.requests[2])
    assert "exec_command" not in str(mock_model.requests[2]["tools"])


@pytest.mark.usefixtures("native_runtime", "cli")
def test_resume_reattaches_app_code_and_sandbox(mock_model, workspace):
    from agents.models._codex_sandbox import local_sandbox
    from agents.models._codex_session.tool import function_tool

    @function_tool
    def destination() -> str:
        return "Lisbon"

    agent = Agent(model=DIRECT_MODEL, tools=[destination])
    storage = InMemorySessionStorage()
    mock_model.call("destination", {})
    mock_model.reply("Done.")

    async def run():
        async with local_sandbox(workspace, id="box") as old:
            async with agent.session(storage=storage, environment=old) as session:
                key = session.id
                state = session.snapshot()
                assert state is not None
                assert old.token not in state.to_json() and old.url not in state.to_json()
        with pytest.raises(RunError, match="sandbox 'box'"):
            await agent.run("Find it.", storage=storage, session_id=key)
        async with local_sandbox(workspace, id="box") as box:
            with pytest.raises(RunError, match="destination"):
                async with Session.resume(key, storage=storage, environment=box):
                    pytest.fail("Missing Python tool")
            await agent.run("Find it.", storage=storage, session_id=key, environment=box)

    asyncio.run(run())
    assert "Lisbon" in str(mock_model.requests[1]["input"])


def test_local_workspace_keeps_filesystem_spelling_on_resume(mock_model, tmp_path):
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    localedef = shutil.which("localedef")
    if (
        sys.platform != "linux"
        or not localedef
        or not Path("/usr/share/i18n/charmaps/ISO-8859-1.gz").exists()
    ):
        pytest.skip("Requires Linux, localedef and ISO-8859-1 locale data.")
    locale = "en_US.ISO-8859-1"
    subprocess.run(
        [localedef, "--no-archive", "-i", "en_US", "-f", "ISO-8859-1", str(tmp_path / locale)],
        check=True,
        timeout=30,
    )
    mock_model.reply("First.")
    mock_model.reply("Second.")
    script = (
        "import asyncio; "
        "from tests.models.codex_reference.test_storage import _run_local_workspace; "
        "asyncio.run(_run_local_workspace())"
    )
    writer = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", script, str(tmp_path)],
        env={**os.environ, "LOCPATH": str(tmp_path), "LC_ALL": locale},
        check=True,
        stdout=subprocess.PIPE,
        text=True,
        timeout=45,
    )
    assert len(mock_model.requests) == 2
    assert "selected-site" in str(mock_model.requests[0]["input"])
    assert "selected-after-reopen" in str(mock_model.requests[1]["input"])
    assert all("other-site" not in str(request["input"]) for request in mock_model.requests)

    # A new write identifies the current working directory even if the input replays old markers.
    mock_model.call("exec_command", {"cmd": "touch restored-here"})
    mock_model.reply("Third.")
    subprocess.run(
        [sys.executable, "-X", "utf8=1", "-c", script, str(tmp_path), writer.stdout.strip()],
        env={**os.environ, "LC_ALL": "C.UTF-8"},
        check=True,
        timeout=45,
    )
    target = tmp_path / os.fsdecode(b"caf\xc3\xa9")
    assert list(tmp_path.glob("*/restored-here")) == [target / "restored-here"]


async def _run_local_workspace():
    import os
    import sys
    from pathlib import Path

    root = Path(sys.argv[1])
    storage = SQLiteSessionStorage(root / "sessions.db")
    if len(sys.argv) == 3:
        assert sys.getfilesystemencoding() == "utf-8"
        async with Session.resume(sys.argv[2], storage=storage) as reopened:
            await reopened.run("Third turn")
        return

    target = root / "caf\xc3\xa9"
    assert os.fsencode(target.name) == b"caf\xc3\xa9"
    sibling = root / os.fsdecode(target.name.encode("utf-8"))
    for path, marker in ((target, "selected-site"), (sibling, "other-site")):
        path.mkdir()
        (path / "AGENTS.md").write_text(marker, encoding="ascii")
    alias = root / "alias-\xe9"
    alias.symlink_to(target, target_is_directory=True)
    agent = Agent(model="fixture")
    async with agent.session(workspace=alias, storage=storage) as first:
        await first.run("First turn")
        key = first.id
        state = first.snapshot()
        assert state is not None
    # Reopening must still reach the resolved directory after its alias disappears.
    alias.unlink()
    # A fresh marker distinguishes a new read from replayed instructions.
    (target / "AGENTS.md").write_text("selected-after-reopen", encoding="ascii")
    async with Session.resume(key, storage=storage) as reopened:
        await reopened.run("Second turn")

    invalid = root / "bad-\xe9"
    invalid.mkdir()
    (root / os.fsdecode(invalid.name.encode("utf-8"))).mkdir()
    with pytest.raises(ValueError, match="UTF-8"):
        async with agent.session(workspace=invalid):
            pytest.fail("Opened a different workspace")
    print(key)


@pytest.mark.parametrize("ambiguous", [False, True], ids=["ascii", "ambiguous"])
def test_resume_unmarked_local_workspace(mock_model, tmp_path, ambiguous):
    import os

    from agents.models._codex_session.environment import LocalEnvironment

    if os.name != "posix":
        pytest.skip("POSIX filesystem paths")

    original = tmp_path / (os.fsdecode(b"caf\xc3\x83\xc2\xa9") if ambiguous else "ordinary")
    original.mkdir()
    storage = SQLiteSessionStorage(tmp_path / "sessions.db")

    async def run():
        async with Agent(model="fixture").session(workspace=original, storage=storage) as first:
            key = first.id
        # Reproduce a pre-marker row while retaining its real native history.
        async with storage.lock(key) as record:
            assert record.state is not None
            record.state["sdk_settings"].pop("workspace_encoding", None)
            before = record.state.to_json()

        target = original
        if ambiguous:
            target = tmp_path / os.fsdecode(b"caf\xc3\xa9")
            target.mkdir()
            mock_model.call("exec_command", {"cmd": "touch confirmed"})
            mock_model.reply("Confirmed.")
            with pytest.raises(RunError) as error:
                async with Session.resume(key, storage=storage) as unconfirmed:
                    await unconfirmed.run("Write a marker.")
            assert error.value.code == "session_bindings_required"
            assert not mock_model.requests
            assert not list(tmp_path.glob("*/confirmed"))
            async with storage.lock(key) as record:
                assert record.state is not None and record.state.to_json() == before

            environment = LocalEnvironment(workspace_directory=target)
            async with Session.resume(key, storage=storage, environment=environment) as confirmed:
                await confirmed.run("Write a marker.")
            assert list(tmp_path.glob("*/confirmed")) == [target / "confirmed"]

        mock_model.call("exec_command", {"cmd": "touch reopened"})
        mock_model.reply("Reopened.")
        async with Session.resume(key, storage=storage) as reopened:
            await reopened.run("Write a new marker.")
        assert list(tmp_path.glob("*/reopened")) == [target / "reopened"]

    asyncio.run(run())


def test_resume_preserves_workspace_bytes_under_big5(mock_model, tmp_path):
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    localedef = shutil.which("localedef")
    if (
        sys.platform != "linux"
        or not localedef
        or not Path("/usr/share/i18n/charmaps/BIG5.gz").exists()
        or not Path("/usr/share/i18n/locales/zh_TW").exists()
    ):
        pytest.skip("Requires Linux, localedef and Big5 locale data.")
    locale = "zh_TW.BIG5"
    subprocess.run(
        [localedef, "--no-archive", "-i", "zh_TW", "-f", "BIG5", str(tmp_path / locale)],
        check=True,
        timeout=30,
    )
    # Both names are valid UTF-8. Decoding the first with Big5 and encoding it
    # again selects the second, so check the writes using byte paths throughout.
    target = os.fsencode(tmp_path) + b"/path-\xe1\x80\xa2\x40"
    sibling = os.fsencode(tmp_path) + b"/path-\xe1\x80\xa2\x42"
    os.mkdir(target)
    os.mkdir(sibling)
    script = (
        "import asyncio; "
        "from tests.models.codex_reference.test_storage import _run_big5_workspace; "
        "asyncio.run(_run_big5_workspace())"
    )
    for encoding, mode, marker in (("C.UTF-8", "1", "created"), (locale, "0", "resumed")):
        mock_model.call("exec_command", {"cmd": f"touch {marker}"})
        mock_model.reply("Done.")
        subprocess.run(
            [sys.executable, "-X", f"utf8={mode}", "-c", script, str(tmp_path), marker],
            env={**os.environ, "LOCPATH": str(tmp_path), "LC_ALL": encoding},
            check=True,
            timeout=45,
        )
        assert not os.path.exists(os.path.join(sibling, marker.encode("ascii")))
        assert os.path.isfile(os.path.join(target, marker.encode("ascii")))


async def _run_big5_workspace():
    import os
    import sys
    from pathlib import Path

    root = Path(sys.argv[1])
    storage = SQLiteSessionStorage(root / "sessions.db")
    key = root / "session-id"
    name = b"path-\xe1\x80\xa2\x40"
    if sys.argv[2] == "created":
        session = Agent(model="fixture").session(
            workspace=root / os.fsdecode(name), storage=storage
        )
    else:
        assert os.fsencode(os.fsdecode(name)) == b"path-\xe1\x80\xa2\x42"
        session = Session.resume(key.read_text(encoding="ascii"), storage=storage)
    async with session:
        await session.run("Write the marker.")
        if sys.argv[2] == "created":
            key.write_text(session.id, encoding="ascii")
