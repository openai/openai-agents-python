"""Check the embedded Codex version or sign in with ChatGPT."""

import argparse
import subprocess
import sys
from importlib import import_module

from openai_agents.codex import codex_version


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="python -I -m openai_agents.codex",
        description="Print the embedded Codex version or sign in with ChatGPT.",
    )
    parser.add_argument("--version", action="store_true", help="Print the embedded Codex version.")
    login = parser.add_subparsers(dest="command").add_parser(
        "login",
        help="Sign in with ChatGPT or check your login status.",
        description="Open a browser to sign in with ChatGPT.",
        allow_abbrev=False,
    )
    mode = login.add_mutually_exclusive_group()
    mode.add_argument("--device-auth", action="store_true", help="Sign in using a device code.")
    mode.add_argument("action", nargs="?", choices=["status"], help="Show the current Codex login.")

    argv = sys.argv[1:]
    args = parser.parse_args(argv)
    if args.version or args.command is None:
        print(codex_version())
        return 0

    # Require isolation at startup, before Python can search the working directory for the CLI.
    if not sys.flags.isolated:
        login.error("Start Python in isolated mode with -I before -m.")

    # Codex owns the terminal interaction, OAuth flow and credential store.
    executable = import_module("codex_cli_bin").bundled_codex_path()
    try:
        return subprocess.call([executable, *argv])
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
