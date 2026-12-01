"""Run the installed exec-server directly or register it with a trusted gateway."""

import argparse
import os
import sys
from pathlib import Path

from . import _BEARER
from ._server import DIGEST_ENV, SHA256_HEX, cli_command, digest

GATEWAY_ENV = "AGENTS_CODEX_GATEWAY_TOKEN"


def _gateway(url: str, clean: dict[str, str], command: tuple[Path, ...]) -> None:
    from ._launcher import run, validate_gateway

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
    if sys.platform == "win32":
        run(command, url, clean[DIGEST_ENV], credential)
        return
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
                "--gateway-fd",
                str(reader),
                *map(str, command),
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
        command = cli_command()
    except (OSError, RuntimeError) as error:
        parser.error(str(error))
    if args.gateway is not None:
        try:
            _gateway(args.gateway, clean, command)
        except (ValueError, OSError, RuntimeError) as error:
            parser.error(str(error))
        return
    if sys.platform == "win32":
        from ._launcher import run

        try:
            run(command, args.listen, hashed, None)
        except (ValueError, OSError, RuntimeError) as error:
            parser.error(str(error))
        return
    os.execve(
        sys.executable,
        [
            sys.executable,
            "-I",
            "-m",
            "agents.models._codex_sandbox._launcher",
            args.listen,
            *map(str, command),
        ],
        clean,
    )


if __name__ == "__main__":
    main()
