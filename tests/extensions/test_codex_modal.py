"""Exercise the private VM scope without a Modal account or a network connection."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agents.extensions._codex_modal import modal_sandbox


class FakeModal:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.packages: list[str] = []
        self.block = ""
        self.entered = asyncio.Event()
        self.resume = asyncio.Event()
        self.failures: dict[str, RuntimeError] = {}
        self.address = ("peer.modal.test", 8443)
        self.command: tuple[str, ...] = ()
        self.options: dict[str, Any] = {}
        self.app = object()

    async def step(self, name: str) -> None:
        self.calls.append(name)
        if name == self.block:
            self.entered.set()
            await self.resume.wait()
        if name in self.failures:
            raise self.failures[name]

    async def lookup(self, name: str, *, create_if_missing: bool) -> object:
        assert create_if_missing
        self.app_name = name
        await self.step("lookup")
        return self.app

    def image(self, *, python_version: str) -> FakeModal:
        assert python_version == "3.12"
        return self

    def apt_install(self, *packages: str) -> FakeModal:
        self.packages.extend(packages)
        return self

    def pip_install(self, package: str) -> FakeModal:
        self.packages.append(package)
        return self

    def workdir(self, directory: str) -> FakeModal:
        assert directory == "/workspace"
        return self

    async def create(self, *args: str, **options: Any) -> Any:
        self.command = args
        self.options = options
        await self.step("create")
        return SimpleNamespace(
            object_id="sb-test",
            wait_until_ready=SimpleNamespace(aio=self.ready),
            tunnels=SimpleNamespace(aio=self.tunnels),
            terminate=SimpleNamespace(aio=self.terminate),
            detach=SimpleNamespace(aio=self.detach),
        )

    async def ready(self, *, timeout: int) -> None:
        assert timeout == 60
        await self.step("ready")

    async def tunnels(self) -> dict[int, Any]:
        await self.step("tunnels")
        return {9000: SimpleNamespace(tls_socket=self.address)}

    async def terminate(self, *, wait: bool) -> None:
        assert wait
        await self.step("terminate")

    async def detach(self) -> None:
        await self.step("detach")


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> FakeModal:
    fake = FakeModal()
    modal = SimpleNamespace(
        App=SimpleNamespace(lookup=SimpleNamespace(aio=fake.lookup)),
        Image=SimpleNamespace(debian_slim=fake.image),
        Sandbox=SimpleNamespace(create=SimpleNamespace(aio=fake.create)),
    )
    monkeypatch.setitem(sys.modules, "modal", modal)
    monkeypatch.setitem(
        sys.modules, "modal.sandbox", SimpleNamespace(Probe=SimpleNamespace(with_tcp=lambda p: p))
    )
    # A launcher can provision the peer without the native provider wheel.
    monkeypatch.setitem(sys.modules, "agents.models._codex_native", None)
    return fake


async def test_authenticated_peer_and_vm_command(
    service: FakeModal, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.models._codex_sandbox import Sandbox

    monkeypatch.setenv("CODEX_HOME", "/caller/home")
    async with modal_sandbox(app_name="my-app", timeout=123) as peer:
        assert isinstance(peer, Sandbox)
        assert (peer.id, peer.cwd, peer.url) == (
            "sb-test",
            "/workspace",
            "wss://peer.modal.test:8443",
        )
        assert service.calls == ["lookup", "create", "ready", "tunnels"]
        assert service.app_name == "my-app"
        assert service.packages == ["bubblewrap", "ripgrep", "openai-codex-cli-bin==0.172.0"]
        assert service.options == {
            "app": service.app,
            "image": service,
            "runtime": "vm",
            "encrypted_ports": [9000],
            "readiness_probe": 9000,
            "timeout": 123,
        }
        assert peer.token and peer.token not in repr((service.command, service.options))
        # Run the actual VM entry point with a stand-in for the wheel's binary resolver.
        python, isolated, flag, program, *args = service.command
        assert (python, isolated, flag) == ("python", "-I", "-c")
        binary = Path("/image/bin/codex")
        launched: list[tuple[str, list[str]]] = []
        with monkeypatch.context() as patch:
            patch.setitem(
                sys.modules, "codex_cli_bin", SimpleNamespace(bundled_codex_path=lambda: binary)
            )
            patch.setattr(sys, "argv", ["-c", *args])
            patch.setattr(os, "execv", lambda path, argv: launched.append((path, argv)))
            exec(program, {})
        assert launched == [
            (
                str(binary),
                [
                    str(binary),
                    "exec-server",
                    "--listen",
                    "ws://0.0.0.0:9000",
                    "--ws-auth",
                    "capability-token",
                    "--ws-token-sha256",
                    hashlib.sha256(peer.token.encode()).hexdigest(),
                ],
            )
        ]
    assert service.calls[-2:] == ["terminate", "detach"]
    assert os.environ["CODEX_HOME"] == "/caller/home"
    async with modal_sandbox() as other:
        assert other.token != peer.token
        assert service.app_name == "agents-codex-sdk"
        assert service.options["timeout"] == 300


@pytest.mark.parametrize(
    "stage", ["lookup", "create", "ready", "tunnels", "body", "terminate", "detach"]
)
async def test_failure_cleans_up_only_allocated_vm(service: FakeModal, stage: str) -> None:
    primary = RuntimeError(stage)
    service.failures[stage] = primary
    if stage in ("ready", "body", "terminate"):
        service.failures["detach"] = RuntimeError("secondary")
    with pytest.raises(RuntimeError) as caught:
        async with modal_sandbox():
            await service.step("body")
    assert caught.value is primary
    releases = [s for s in service.calls if s in ("terminate", "detach")]
    assert releases == ([] if stage in ("lookup", "create") else ["terminate", "detach"])


@pytest.mark.parametrize("stage", ["create", "ready", "body", "terminate", "detach"])
async def test_repeated_cancellation_waits_for_release(service: FakeModal, stage: str) -> None:
    service.block = stage

    async def use() -> None:
        async with modal_sandbox():
            await service.step("body")

    task = asyncio.create_task(use())
    try:
        await asyncio.wait_for(service.entered.wait(), 3)
        task.cancel("first")
        await asyncio.sleep(0)
        task.cancel("second")
    finally:
        service.resume.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert service.calls[-2:] == ["terminate", "detach"]
    assert service.calls.count("terminate") == service.calls.count("detach") == 1


async def test_rejects_invalid_tls_tunnel_and_releases(service: FakeModal) -> None:
    service.address = ("not/a/host", 443)
    with pytest.raises(RuntimeError, match="TLS tunnel"):
        async with modal_sandbox():
            pytest.fail("yielded an invalid peer")
    assert service.calls[-2:] == ["terminate", "detach"]


async def test_optional_client_checked_before_provisioning(
    service: FakeModal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "modal", None)
    with pytest.raises(ImportError, match="modal>=1.6"):
        async with modal_sandbox():
            pytest.fail("allocated without Modal")
    assert service.calls == []


async def test_old_modal_client_rejected_before_lookup(
    service: FakeModal, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def old_create(*args: str, timeout: int = 300) -> None:
        pytest.fail("allocated with an incompatible Modal client")

    monkeypatch.setattr(sys.modules["modal"].Sandbox.create, "aio", old_create)
    with pytest.raises(RuntimeError, match="VM-capable"):
        async with modal_sandbox():
            pytest.fail("used an incompatible client")
    assert service.calls == []


async def test_body_error_survives_cancelled_and_failed_cleanup(
    service: FakeModal, caplog: pytest.LogCaptureFixture
) -> None:
    primary = RuntimeError("caller failed")
    service.block = "terminate"

    async def use() -> None:
        async with modal_sandbox() as peer:
            service.failures["terminate"] = RuntimeError("secondary", peer.token)
            service.failures["detach"] = RuntimeError("secondary", peer.token)
            raise primary

    task = asyncio.create_task(use())
    try:
        await asyncio.wait_for(service.entered.wait(), 3)
        task.cancel()
    finally:
        service.resume.set()
    with pytest.raises(RuntimeError) as caught:
        await asyncio.wait_for(task, 3)
    assert caught.value is primary
    assert service.calls[-2:] == ["terminate", "detach"]
    assert "Could not confirm" in caplog.text
    assert "secondary" not in caplog.text


async def test_guest_cli_matches_installed_core(
    service: FakeModal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        sys.modules, "agents.models._codex_native", SimpleNamespace(CODEX_VERSION="0.173.0")
    )
    async with modal_sandbox():
        assert service.packages[-1] == "openai-codex-cli-bin==0.173.0"
