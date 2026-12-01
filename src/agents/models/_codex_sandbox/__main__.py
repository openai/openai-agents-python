"""Run the installed exec-server directly or register it with a trusted gateway."""

import argparse
import asyncio
import os
import signal
import sys
from pathlib import Path

from . import _BEARER
from ._server import DIGEST_ENV, SHA256_HEX, installed_cli, serve

GATEWAY_ENV = "AGENTS_CODEX_GATEWAY_TOKEN"


async def _run(executable: Path, listen: str) -> None:
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        async with serve(executable, listen, os.environ.get(DIGEST_ENV, ""), cwd=Path.cwd()) as (
            process,
            url,
        ):
            print(url, flush=True)
            if await process.wait():
                raise RuntimeError("The executor exited unexpectedly.")
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def _gateway(url: str, clean: dict[str, str]) -> None:
    if sys.platform == "win32":
        raise ValueError("The gateway launcher requires POSIX pipe support.")

    from ._launcher import validate_gateway
    from ._tunnel import digest

    validate_gateway(url)
    credential = os.environ.pop(GATEWAY_ENV, "")
    if not _BEARER.fullmatch(credential) or digest(credential) == clean[DIGEST_ENV]:
        raise ValueError(f"Set {GATEWAY_ENV} to a separate gateway registration token.")
    # Preserve the trusted launcher's explicit private CA for outbound TLS only.
    # serve() builds a separate environment for the executor and its commands.
    if ca := os.environ.get("SSL_CERT_FILE"):
        if not os.path.isabs(ca):
            raise ValueError("SSL_CERT_FILE must be an absolute path.")
        clean["SSL_CERT_FILE"] = ca
    # Avoid leaving the registration bearer in the long-lived process's initial environment
    # or argv. Only this anonymous pipe crosses exec; the local server never inherits it.
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as source:
        with os.fdopen(writer, "wb") as sink:
            if len(credential) > os.fpathconf(writer, "PC_PIPE_BUF"):
                raise ValueError("Gateway token too long.")
            sink.write(credential.encode("ascii"))
        os.set_inheritable(source.fileno(), True)
        os.execve(
            sys.executable,
            [
                sys.executable,
                "-I",
                "-m",
                "agents.models._codex_sandbox._launcher",
                url,
                str(reader),
            ],
            clean,
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=f"Set {DIGEST_ENV} to the token digest. Gateway mode also requires {GATEWAY_ENV}.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--listen", help="ws://IP:PORT listener")
    mode.add_argument("--gateway", help="Trusted gateway, wss://host/sandboxes/ID")
    args = parser.parse_args()
    # Re-exec the long-lived supervisor so its original process environment cannot retain
    # caller credentials. Isolated mode resolves the installed SDK, ignoring caller PYTHONPATH.
    hashed = os.environ.get(DIGEST_ENV, "").lower()
    if not SHA256_HEX.fullmatch(hashed):
        parser.error(
            f"Set {DIGEST_ENV} to the 64-digit SHA-256 hex digest of the capability token."
        )
    clean = {"PATH": os.defpath, "LC_ALL": "C.UTF-8", DIGEST_ENV: hashed}
    try:
        clean["CODEX_PATH"] = str(installed_cli())
    except (OSError, RuntimeError) as error:
        parser.error(str(error))
    if args.gateway is not None:
        try:
            _gateway(args.gateway, clean)
        except (ValueError, OSError) as error:
            parser.error(str(error))
        return
    if sys.platform == "win32":
        parser.error("The local executor supervisor requires POSIX process groups.")
    if dict(os.environ) != clean:
        os.execve(
            sys.executable,
            [sys.executable, "-I", "-m", "agents.models._codex_sandbox", *sys.argv[1:]],
            clean,
        )
    try:
        asyncio.run(_run(Path(clean["CODEX_PATH"]), args.listen))
    except (asyncio.CancelledError, KeyboardInterrupt):
        return
    except (ValueError, OSError, RuntimeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
