"""Exercise the bundled JavaScript process without starting an agent or a model."""

import asyncio
import shlex
import sys
from pathlib import Path

import codex_cli_bin
import pytest

from openai_agents.codex import RunError
from openai_agents.experimental._catalog import select_names

_STOCK = {"name": "stock", "description": "Count available widgets."}


def test_only_metadata_is_visible_and_cells_do_not_share_state():
    async def run():
        tools = [{"name": f"tool_{i}", "description": "Unrelated."} for i in range(200)]
        tools.insert(147, _STOCK)
        assert await select_names(
            """
            if (ALL_TOOLS.length !== 201) throw Error("wrong size");
            globalThis.remember = 1;
            for (const key of ["fetch", "process", "require", "WebSocket", "ArrayBuffer"]) {
                if (key in globalThis) throw Error("unexpected host API");
            }
            text(ALL_TOOLS.filter(t => t.description.includes("widgets")).map(t => t.name));
            """,
            tools,
        ) == ["stock"]
        assert await select_names("text(globalThis.remember ? ['stock'] : []);", [_STOCK]) == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "source",
    [
        "try { await tools[ALL_TOOLS[0].name]({}); } catch {} text(['stock']);",
        "try { await notify('blocked'); } catch {} text(['stock']);",
        "eval('text([])')",
        "ALL_TOOLS.filter(t => t.description.includes('widgets')).map(t => t.name)",
        "text(['stock', 'stock']);",
        "text(['private_inventory']);",
        "text(['stock']); text([]);",
        "text(['x'.repeat(65536)]);",
        "throw new Error('sensitive-message');",
        "function invalid syntax",
    ],
)
def test_rejects_callbacks_malformed_selections_and_script_errors(source):
    with pytest.raises(RunError) as error:
        asyncio.run(select_names(source, [_STOCK]))
    assert "sensitive-message" not in str(error.value)
    assert "private_inventory" not in str(error.value)


@pytest.mark.parametrize("source", ["while (true) {}", "await new Promise(() => {});"])
def test_unfinished_cell_cannot_block_the_next_query(source):
    async def run():
        with pytest.raises(RunError):
            await asyncio.wait_for(select_names(source, [_STOCK]), timeout=15)
        assert await select_names("text(['stock']);", [_STOCK]) == ["stock"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "source, tools",
    [
        (" " * 65536 + "text([])", [_STOCK]),
        ("text([])", [_STOCK, _STOCK]),
        ("text([])", [_STOCK, dict(_STOCK, name="stock-")]),
        ("text([])", [dict(_STOCK, description="x" * (1024 * 1024))]),
        ("text(ALL_TOOLS.map(t => t.name))", [dict(_STOCK, name=f"t{i}") for i in range(101)]),
    ],
    ids=["source", "duplicate", "identifier", "metadata", "selection-count"],
)
def test_catalog_limits(source, tools):
    with pytest.raises(RunError):
        asyncio.run(select_names(source, tools))


@pytest.mark.skipif(sys.platform != "linux", reason="Uses /proc to observe the bundled process")
@pytest.mark.parametrize("case", ["cancel", "crash", "timeout", "heap"])
def test_catalog_reaps_the_host(monkeypatch, tmp_path, case):
    # Observe the actual subprocess without relying on the SDK's in-process session state.
    host = Path(codex_cli_bin.bundled_codex_path()).with_name("codex-code-mode-host")
    wrapper = tmp_path / host.name
    marker = tmp_path / "pid"
    launch = {"crash": "exit 2", "cancel": "read -r wait_for_handshake"}.get(
        case, f'exec {shlex.quote(str(host))} "$@"'
    )
    wrapper.write_text(f"#!/bin/sh\nulimit -c 0\necho $$ > {shlex.quote(str(marker))}\n{launch}\n")
    wrapper.chmod(0o700)
    monkeypatch.setattr(codex_cli_bin, "bundled_codex_path", lambda: str(tmp_path / "codex"))

    async def run():
        source = "while (true) {}"
        if case == "heap":
            source = """
                const data = [];
                for (let i = 0; i < 8; i++) data.push(new Array(5_000_000).fill(i));
                text(data.length ? ['stock'] : []);
            """
        task = asyncio.create_task(select_names(source, [_STOCK]))
        # The child process and the kernel signal state through files, not asyncio events.
        while not marker.exists() and not task.done():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        if case == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(RunError):
                await task
        pid = int(marker.read_text())
        process = Path(f"/proc/{pid}")
        while await asyncio.to_thread(process.exists):  # noqa: ASYNC110
            await asyncio.sleep(0.01)

    asyncio.run(asyncio.wait_for(run(), timeout=15))
