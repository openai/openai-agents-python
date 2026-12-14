"""Launch an authenticated exec-server in the sandbox."""

import argparse
import os
import sys

from openai_agents.codex.sandbox import validate_token
from openai_agents.codex.sandbox._server import (
    GATEWAY_TOKEN,
    SANDBOX_TOKEN_SHA256,
    SHA256_HEX,
    digest,
    server_command,
    server_env,
)


def _sandbox_digest() -> str:
    hashed = os.environ.pop(SANDBOX_TOKEN_SHA256, "").lower()
    if not SHA256_HEX.fullmatch(hashed):
        raise ValueError(f"Set {SANDBOX_TOKEN_SHA256} to the token's 64-digit SHA-256 hex digest")
    return hashed


def _gateway(url: str, hashed: str, credential: str) -> None:
    try:
        from openai_agents.codex.sandbox._launcher import run, validate_gateway
    except ModuleNotFoundError as error:
        if error.name == "websockets":
            raise ValueError("Install openai-agents on the launcher") from error
        raise
    validate_gateway(url)
    if digest(credential) == hashed:
        raise ValueError("Use distinct sandbox and gateway tokens")
    if sys.platform == "win32" or os.name != "posix":
        run(url, hashed, credential)
        return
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
        command = [
            sys.executable,
            "-I",
            "-m",
            "openai_agents.codex.sandbox._launcher",
            url,
            hashed,
            str(reader),
        ]
        os.execve(sys.executable, command, server_env())


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            f"Set {SANDBOX_TOKEN_SHA256} in both modes. Gateway mode also requires {GATEWAY_TOKEN}."
        ),
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--listen", help="Direct exec-server listener, ws://IP:PORT")
    mode.add_argument("--gateway", help="Gateway engine URL, wss://host/sandboxes/ID")
    args = parser.parse_args()
    try:
        hashed = _sandbox_digest()
        if args.listen is not None:
            command = server_command(args.listen, hashed)
            os.execve(command[0], command, server_env())
        else:
            credential = os.environ.pop(GATEWAY_TOKEN, None)
            if not credential:
                raise ValueError(f"Set {GATEWAY_TOKEN} before starting the sandbox")
            validate_token(credential)
            _gateway(args.gateway, hashed, credential)
    except (ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
