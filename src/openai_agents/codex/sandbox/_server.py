import asyncio
import hashlib
import os
import re
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from importlib import import_module
from pathlib import Path

SANDBOX_TOKEN_SHA256 = "AGENTS_CODEX_SANDBOX_TOKEN_SHA256"
GATEWAY_TOKEN = "AGENTS_CODEX_GATEWAY_TOKEN"
SHA256_HEX = re.compile("[a-f0-9]{64}")


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def server_command(listen: str, token_digest: str) -> list[str]:
    args = server_args(listen, token_digest)
    try:
        executable = import_module("codex_cli_bin").bundled_codex_path()
    except ModuleNotFoundError as error:
        if error.name != "codex_cli_bin":
            raise
        directories = [entry for entry in os.get_exec_path() if Path(entry).is_absolute()]
        executable = None
        name = "codex.exe" if os.name == "nt" else "codex"
        for directory in directories:
            executable = shutil.which(str(Path(directory) / name))
            if executable is not None:
                break
        if executable is None:
            raise FileNotFoundError(
                "Install openai-codex-cli-bin or put codex in an absolute PATH directory"
            ) from None
    return [str(executable), *args]


def server_args(listen: str, token_digest: str) -> list[str]:
    if not listen.startswith("ws://"):
        raise ValueError("exec-server requires a ws://IP:PORT listener")
    return [
        "exec-server",
        "--listen",
        listen,
        "--ws-auth",
        "capability-token",
        "--ws-token-sha256",
        token_digest,
    ]


def server_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        SANDBOX_TOKEN_SHA256,
        "AGENTS_CODEX_SANDBOX_TOKEN",
        GATEWAY_TOKEN,
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "CODEX_ACCESS_TOKEN",
    ):
        env.pop(key, None)
    return env


@asynccontextmanager
async def loopback_server(
    token_digest: str, *, cwd: Path | None = None
) -> AsyncIterator[tuple[asyncio.subprocess.Process, str]]:
    process = await asyncio.create_subprocess_exec(
        *server_command("ws://127.0.0.1:0", token_digest),
        cwd=cwd,
        env=server_env(),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
    )
    assert process.stdout is not None
    try:
        line = await asyncio.wait_for(process.stdout.readline(), timeout=15)
        url = line.decode().strip()
        if not re.fullmatch(r"ws://127\.0\.0\.1:[1-9][0-9]*", url):
            raise RuntimeError("exec-server failed to announce a loopback listener")
        yield process, url
    finally:
        with suppress(ProcessLookupError):
            process.terminate()
        try:
            await asyncio.wait_for(process.communicate(), timeout=5)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
