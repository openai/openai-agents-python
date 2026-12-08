"""Verify the installed Classic package as well as the build input that supplies it."""

import hashlib
import shutil
import subprocess
import sys
from importlib.resources import files
from pathlib import Path

import pytest

SUPPORT = Path(__file__).resolve().parents[3] / "build_support"


def test_installed_classic_modules_match_the_release():
    package = files("openai_agents.classic")
    for line in (SUPPORT / "classic.sha256").read_text(encoding="utf-8").splitlines():
        expected, name = line.split("  ")
        assert hashlib.sha256(package.joinpath(name).read_bytes()).hexdigest() == expected, name


@pytest.fixture
def checkout(tmp_path):
    support = tmp_path / "build_support"
    support.mkdir()
    for name in ("classic.py", "classic.txt"):
        shutil.copyfile(SUPPORT / name, support / name)
    source = tmp_path / "release"
    source.mkdir()
    lock = []
    for name in ("first.py", "nested/second.py"):
        data = name.encode()
        path = source / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
        lock.append(f"{hashlib.sha256(data).hexdigest()}  {name}")
    (support / "classic.sha256").write_text("\n".join(lock), encoding="utf-8")
    package = tmp_path / "src/openai_agents/classic"
    package.mkdir(parents=True)
    return package, source, [sys.executable, "-I", str(support / "classic.py"), str(source)]


def test_classic_preparation_repairs_missing_modules_and_preserves_local_files(checkout):
    package, source, command = checkout
    local = package / "custom.py"
    local.write_bytes(b"local")
    (source / "custom.py").write_bytes(b"upstream")
    subprocess.run(command, check=True)
    (package / "first.py").unlink()
    subprocess.run(command, check=True)
    assert (package / "first.py").read_bytes() == b"first.py"
    assert (package / "nested/second.py").read_bytes() == b"nested/second.py"
    assert local.read_bytes() == b"local"


def test_classic_preparation_rejects_unverified_input_before_writing(checkout):
    package, source, command = checkout
    (source / "nested/second.py").write_bytes(b"unexpected")
    result = subprocess.run(command, capture_output=True)
    assert result.returncode != 0
    assert b"checksum mismatch" in result.stderr
    assert not (package / "first.py").exists()


def test_classic_preparation_keeps_an_edited_module(checkout):
    package, _, command = checkout
    edited = package / "first.py"
    edited.write_bytes(b"work in progress")
    result = subprocess.run(command, capture_output=True)
    assert result.returncode != 0
    assert b"Modified Classic module" in result.stderr
    assert edited.read_bytes() == b"work in progress"
