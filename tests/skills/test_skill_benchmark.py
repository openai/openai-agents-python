"""Exercise the benchmark offline, including the external CLI and reporting boundaries."""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import threading
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from integration_tests import _skill_codex as cli, skill_benchmark as bench
from integration_tests._skill_eval import service_catalog
from integration_tests._skill_results import compare, read_run


def arguments(root: Path, **options: Any) -> argparse.Namespace:
    return argparse.Namespace(
        **{
            "models": ["test-model"],
            "suite": "smoke",
            "root": root,
            "baseline": None,
            "jobs": 2,
            "codex_version": None,
            "matrix": False,
            "sdk_only": False,
            "reuse_codex": None,
            "dry_run": False,
            "prices": None,
            **options,
        }
    )


def test_live_guard_precedes_install_and_offline_plan_needs_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY_SOURCE", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(cli, "install", lambda *_: pytest.fail("Unexpected install"))
    with pytest.raises(SystemExit, match="service-account"):
        bench.run(arguments(tmp_path))
    monkeypatch.setattr(sys, "argv", ["bench", "run", "--models", "m1", "m2", "--dry-run"])
    assert bench.main() == 0
    assert "210 SDK trials, 210 new Codex trials. Codex latest" in capsys.readouterr().out
    with pytest.raises(ValueError, match="exact"):
        bench.run(arguments(tmp_path, dry_run=True, codex_version="file:other"))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("requested", ["latest", "0.178.0"])
def test_install_pins_and_checks_the_local_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requested: str
) -> None:
    # Exercise the actual argument and environment boundary without downloading packages.
    calls = []
    version = "0.179.0" if requested == "latest" else requested
    observed = version
    monkeypatch.setenv("NPM_CONFIG_REGISTRY", "https://mirror.invalid/")
    monkeypatch.setenv("NPM_CONFIG_USERCONFIG", "relative.npmrc")

    def command(args: tuple[str, ...], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert not {"OPENAI_API_KEY", "CODEX_API_KEY"}.intersection(kwargs["env"])
        env = kwargs["env"]
        if args[0] == "npm":
            assert env["NPM_CONFIG_REGISTRY"] == "https://mirror.invalid/"
            assert env["NPM_CONFIG_USERCONFIG"] == str(Path.cwd() / "relative.npmrc")
        else:
            assert "NPM_CONFIG_REGISTRY" not in env and "NPM_CONFIG_USERCONFIG" not in env
        assert kwargs["cwd"] == tmp_path
        calls.append(args)
        stdout = {
            "view": "0.179.0",
            "install": "",
            "--version": "codex-cli " + observed,
            "exec": "--strict-config --disable --ephemeral --json",
            "features": "multi_agent deprecated true",
        }
        return subprocess.CompletedProcess(args, 0, stdout[args[1]])

    monkeypatch.setattr(subprocess, "run", command)
    binary, selected = cli.install(tmp_path, requested)
    assert binary.is_relative_to(tmp_path) and selected == version
    assert any(c[1] == "view" for c in calls) == (requested == "latest")
    install = next(c for c in calls if c[1] == "install")
    assert install[-1] == "@openai/codex@" + version
    assert "--ignore-scripts" in install
    observed = "0.0.0"
    with pytest.raises(RuntimeError, match="differs"):
        cli.install(tmp_path, requested)


def stream(*items: dict[str, Any]) -> str:
    return "\n".join(json.dumps({"type": "item.completed", "item": item}) for item in items)


def test_last_message_and_service_calls_are_independent_of_file_observation() -> None:
    case = bench.workload("smoke")[0]
    answer = {"type": "agent_message", "text": "ready"}
    done = json.dumps(
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 43, "cached_input_tokens": 4, "output_tokens": 6},
        }
    )
    events = stream({"type": "agent_message", "text": "Checking"}, answer) + "\n" + done
    row = cli.score(case, events, ["B17"])
    assert row["outcome"] and not row["target_seen"] and row["usage_complete"]
    assert not cli.score(case, events, ["B17", "B17"])["outcome"]
    body = service_catalog()[0]["library:status"].markdown
    command = stream({"type": "command_execution", "exit_code": 0, "aggregated_output": body})
    wrong = cli.score(case, command + "\n" + events, ["D49"])
    assert wrong["target_seen"] and not wrong["outcome"]
    assert body not in json.dumps(wrong)
    with pytest.raises(ValueError, match="Incomplete"):
        cli.score(case, stream(answer), ["B17"])


async def test_native_timeout_cleans_process_group_and_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A real CLI would incur charges. Exercise subprocess ownership with a suspended child.
    monkeypatch.setenv("OPENAI_API_KEY_SOURCE", "service-account")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test-only")
    roots = []
    killed = []

    class Child:
        pid = 123

        def __init__(self, command: list[str], **kwargs: Any):
            assert kwargs["start_new_session"] and "OPENAI_API_KEY" not in kwargs["env"]
            assert kwargs["encoding"] == "utf-8"
            assert "--ephemeral" in command and "--strict-config" in command
            desk = kwargs["cwd"]
            roots.append(desk.parent)
            assert (desk / ".agents/skills/library-status/SKILL.md").is_file()
            config = (desk.parent / "home/.codex/config.toml").read_text(encoding="utf-8")
            assert 'inherit = "none"' in config and "enabled = false" in config

        def __enter__(self) -> Child:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def communicate(self, *args: Any, **kwargs: Any) -> None:
            raise subprocess.TimeoutExpired("codex", 1)

    monkeypatch.setattr(subprocess, "Popen", Child)
    monkeypatch.setattr(cli, "signal", SimpleNamespace(SIGKILL=9))
    monkeypatch.setattr(cli.os, "killpg", lambda pid, _: killed.append(pid), raising=False)
    with pytest.raises(subprocess.TimeoutExpired):
        await cli.invoke(Path("codex"), "model", bench.workload("smoke")[1])
    assert killed == [123] and not roots[0].exists()


async def test_cancel_native_workflow_stops_before_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A controlled subprocess exposes the worker lifetime without a CLI or a provider.
    monkeypatch.setenv("OPENAI_API_KEY_SOURCE", "service-account")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test-only")
    monkeypatch.setattr(bench, "AsyncOpenAI", lambda **_: nullcontext())
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    stopped = threading.Event()
    roots = []
    closed = []
    killed = []

    class Child:
        pid = 123
        returncode = 0

        def __init__(self, command: list[str], **kwargs: Any):
            roots.append(kwargs["cwd"].parent)

        def __enter__(self) -> Child:
            return self

        def __exit__(self, *args: Any) -> None:
            closed.append(stopped.is_set() and roots[0].exists())

        def communicate(self, *args: Any, **kwargs: Any) -> tuple[str, None]:
            loop.call_soon_threadsafe(started.set)
            assert stopped.wait(timeout=5)
            thread = {"type": "thread.started", "thread_id": "12345678-0123-4444-8123-123456789abc"}
            reply = stream({"type": "agent_message", "text": "first"})
            return "\n".join(
                [json.dumps(thread), reply, json.dumps({"type": "turn.completed"})]
            ), None

    def stop(pid: int, sig: int) -> None:
        killed.append(pid)
        stopped.set()

    monkeypatch.setattr(subprocess, "Popen", Child)
    monkeypatch.setattr(cli, "signal", SimpleNamespace(SIGKILL=9))
    monkeypatch.setattr(cli.os, "killpg", stop, raising=False)
    workflow = next(c for c in bench.workflows("p0") if len(c.steps) > 1)
    manifest = {"models": ["model"], "arms": ["codex"], "jobs": 1}
    trial = asyncio.create_task(bench.collect(tmp_path, manifest, [workflow], Path("cli"), {}))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        trial.cancel()
        with pytest.raises(asyncio.CancelledError):
            await trial
        assert killed == [123] and closed == [True]
        assert len(roots) == 1 and not roots[0].exists()
        assert not (tmp_path / "trials.jsonl").read_bytes()
    finally:
        stopped.set()


def test_history_reuse_and_offline_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ScriptedModel cannot exercise npm selection, the CLI event adapter or the paid runner guard.
    monkeypatch.setenv("OPENAI_API_KEY_SOURCE", "service-account")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test-only")

    class Client:
        def __init__(self, **kwargs: Any):
            assert kwargs["max_retries"] == 0

        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

    monkeypatch.setattr(bench, "AsyncOpenAI", Client)
    monkeypatch.setattr(bench, "OpenAIResponsesModel", lambda *_: None)
    monkeypatch.setattr(bench, "revision", lambda: "rev")
    # Only the simulated CLI in this test assumes a POSIX host.
    monkeypatch.setattr(bench, "os", SimpleNamespace(name="posix", environ=bench.os.environ))
    monkeypatch.setattr(cli, "install", lambda *_: (Path("codex"), "0.179.0"))
    shared = {
        "seconds": 1,
        "input_tokens": 60,
        "cached_tokens": 10,
        "output_tokens": 3,
        "usage_complete": True,
    }

    async def native(*args: Any) -> dict[str, Any]:
        return {**shared, "target_seen": False, "outcome": True}

    monkeypatch.setattr(cli, "invoke", native)

    async def simulate(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            **shared,
            "positive": args[0].target is not None,
            "reads": 0,
            "procedure": False,
            "outcome": True,
        }

    monkeypatch.setattr(bench, "evaluate", simulate)
    root = tmp_path / "history"
    assert bench.run(arguments(root)) == 0
    first = next(root.iterdir())
    monkeypatch.setattr(cli, "install", lambda *_: pytest.fail("Unexpected npm installation"))
    monkeypatch.setattr(cli, "invoke", lambda *_: pytest.fail("Unexpected native trial"))
    assert bench.run(arguments(root, reuse_codex=first, baseline=first)) == 0
    second = next(p for p in root.iterdir() if p != first)
    m, records = read_run(second)
    assert len(records) == 10 and m["codex_version"] == "0.179.0"
    report = json.loads((second / "report.json").read_text(encoding="utf-8"))["models"][
        "test-model"
    ]
    assert report["summaries"]["full-sdk"]["joint"] == 0
    assert len(report["comparisons"]["full-sdk vs codex"]["both_pass"]) == 5
    assert "previous full-sdk" in (second / "index.html").read_text(encoding="utf-8")
    # Stop after one success and five timeouts, leaving most of the matrix unscheduled.
    attempts = 0

    async def intermittent(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            raise TimeoutError
        return await simulate(*args, **kwargs)

    monkeypatch.setattr(bench, "evaluate", intermittent)
    stopped = tmp_path / "stopped"
    assert bench.run(arguments(stopped, reuse_codex=first, matrix=True, jobs=1)) == 1
    assert attempts == 6
    partial_run = next(stopped.iterdir())
    partial_report = json.loads((partial_run / "report.json").read_text(encoding="utf-8"))[
        "models"
    ]["test-model"]
    assert partial_report["summaries"]["codex"]["observed"] == 5
    assert (
        sum(
            len(pair["both_pass"])
            for label, pair in partial_report["comparisons"].items()
            if label.endswith(" vs codex")
        )
        == 1
    )

    monkeypatch.delenv("OPENAI_API_KEY_SOURCE")
    monkeypatch.setattr(sys, "argv", ["bench", "report", str(second), "--baseline", str(first)])
    assert bench.main() == 0
    lines = (first / "trials.jsonl").read_text(encoding="utf-8").splitlines()
    partial = [line for line in lines if json.loads(line)["arm"] != "codex"]
    (first / "trials.jsonl").write_text("\n".join(partial), encoding="utf-8")
    with pytest.raises(ValueError, match="incomplete"):
        bench.run(arguments(root, reuse_codex=first, dry_run=True))
    (first / "trials.jsonl").write_text("\n".join(lines + lines[:1]), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        read_run(first)


def test_extra_translation_does_not_double_the_weight_of_an_intent() -> None:
    control = [{"case": name, "outcome": False} for name in ("a-en", "a-ja", "b-en")]
    candidate = [{**r, "outcome": r["case"].startswith("a")} for r in control]
    assert compare(candidate, control)["delta"] == 0.5
    candidate[1]["error"] = "timeout"
    assert compare(candidate, control)["delta"] == 0


def test_family_bounds_do_not_claim_parity_on_ties_or_missing_data() -> None:
    hits = [{"case": c.name, "outcome": True} for c in bench.workload("all")]
    misses = [{**r, "outcome": False} for r in hits]
    tie = compare(hits, hits)
    assert tie["families"] == 96
    assert tie["decision"] == "inconclusive" and tie["lower95"] == pytest.approx(
        -0.037697, abs=1e-6
    )
    assert compare(hits, misses)["decision"] == "superior"
    assert (
        compare(hits, [{**misses[0], "error": "timeout"}, *misses[1:]])["decision"]
        == "inconclusive"
    )
