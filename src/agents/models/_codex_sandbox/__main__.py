"""Launch an authenticated exec-server in the sandbox."""

import argparse
import os
import sys
from pathlib import Path

from .._codex_executor import validate_token
from ._server import (
    GATEWAY_TOKEN,
    SANDBOX_TOKEN_SHA256,
    SHA256_HEX,
    cli_command,
    digest,
)


def _sandbox_digest() -> str:
    hashed = os.environ.pop(SANDBOX_TOKEN_SHA256, "").lower()
    if not SHA256_HEX.fullmatch(hashed):
        raise ValueError(f"Set {SANDBOX_TOKEN_SHA256} to the token's 64-digit SHA-256 hex digest")
    return hashed


def _launch(url: str, hashed: str, command: tuple[Path, ...], credential: str | None) -> None:
    try:
        from ._launcher import run, validate_gateway
    except ModuleNotFoundError as error:
        if error.name == "websockets":
            raise ValueError("Install websockets>=15 on the launcher") from error
        raise
    env = {"PATH": os.defpath, "LC_ALL": "C.UTF-8", SANDBOX_TOKEN_SHA256: hashed}
    if credential is not None:
        validate_gateway(url)
        validate_token(credential)
        if digest(credential) == hashed:
            raise ValueError("Use distinct sandbox and gateway tokens")
        if ca := os.environ.get("SSL_CERT_FILE"):
            if not os.path.isabs(ca):
                raise ValueError("SSL_CERT_FILE must be an absolute path.")
            env["SSL_CERT_FILE"] = ca
    if sys.platform == "win32":
        run(command, url, hashed, credential)
        return
    args = [sys.executable, "-I", "-m", "agents.models._codex_sandbox._launcher", url]
    if credential is None:
        os.execve(sys.executable, [*args, *map(str, command)], env)
    # pop() cleans the child environment, but Linux exposes the initial environment
    # of the long-lived launcher in /proc. Replace it and pass the registration
    # credential through an anonymous pipe. Only the sandbox digest survives exec.
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as source:
        with os.fdopen(writer, "wb") as sink:
            if len(credential) > os.fpathconf(writer, "PC_PIPE_BUF"):
                raise ValueError("Gateway token too long")
            sink.write(credential.encode())
        os.set_inheritable(source.fileno(), True)
        os.execve(sys.executable, [*args, "--gateway-fd", str(reader), *map(str, command)], env)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=f"Set {SANDBOX_TOKEN_SHA256} in both modes. Gateway also needs {GATEWAY_TOKEN}.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--listen", help="Direct exec-server listener, ws://IP:PORT")
    mode.add_argument("--gateway", help="Gateway engine URL, wss://host/sandboxes/ID")
    args = parser.parse_args()
    try:
        hashed = _sandbox_digest()
        if args.listen is not None:
            _launch(args.listen, hashed, cli_command(), None)
        else:
            credential = os.environ.pop(GATEWAY_TOKEN, None)
            if not credential:
                raise ValueError(f"Set {GATEWAY_TOKEN} before starting the sandbox")
            _launch(args.gateway, hashed, cli_command(), credential)
    except (ValueError, OSError, RuntimeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
