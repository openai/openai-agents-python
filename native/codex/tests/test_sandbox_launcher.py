"""Executable discovery has to preserve the launcher process boundary."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai_agents.codex.sandbox import _server


def missing_bundle(name):
    raise ModuleNotFoundError(name=name)


def test_bundled_executable_takes_precedence(monkeypatch, tmp_path):
    executable = tmp_path / "bundle"
    monkeypatch.setattr(
        _server,
        "import_module",
        lambda name: SimpleNamespace(bundled_codex_path=lambda: executable),
    )
    monkeypatch.setenv("PATH", "")
    assert _server.server_command("ws://127.0.0.1:0", "abc")[0] == str(executable)


def test_only_missing_bundle_enables_discovery(monkeypatch):
    def broken(_name):
        raise ModuleNotFoundError(name="bundle_dependency")

    monkeypatch.setattr(_server, "import_module", broken)
    with pytest.raises(ModuleNotFoundError) as error:
        _server.server_command("ws://127.0.0.1:0", "abc")
    assert error.value.name == "bundle_dependency"


def test_path_discovery_excludes_relative_entries(monkeypatch, tmp_path):
    monkeypatch.setattr(_server, "import_module", missing_bundle)
    monkeypatch.chdir(tmp_path)
    relative = tmp_path / "relative"
    absolute = tmp_path / "absolute"
    relative.mkdir()
    absolute.mkdir()
    name = "codex.exe" if os.name == "nt" else "codex"
    for directory in (tmp_path, relative, absolute):
        candidate = directory / name
        candidate.write_bytes(b"fixture")
        candidate.chmod(0o700)
    monkeypatch.setenv("PATH", os.pathsep.join(("", ".", "relative", str(absolute))))
    command = _server.server_command("ws://127.0.0.1:0", "abc")
    assert Path(command[0]) == absolute / name
    monkeypatch.chdir(relative)
    assert _server.server_command("ws://127.0.0.1:0", "abc") == command
    monkeypatch.setenv("PATH", os.pathsep.join(("", ".", "relative")))
    with pytest.raises(FileNotFoundError, match="absolute PATH"):
        _server.server_command("ws://127.0.0.1:0", "abc")
