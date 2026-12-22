"""Run the buyer tutorials and compare their output to the printed transcripts.

With no arguments, check first.py using the installed SDK. For the full trial,
pass the matching GitHub release's Source code (zip). This builds the SDK and
runs code from that archive in temporary POSIX environments using your pip configuration.
"""

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

GUIDES = Path(__file__).resolve().parents[1] / "plugins"


def stage(page: Path, work: Path, task: str | None = None) -> str:
    markdown = page.read_text(encoding="utf-8")
    for link in re.findall(r"\]\((\.\./assets/plugins/[^)]+\.py)\)", markdown):
        shutil.copyfile(page.parent / link, work / Path(link).name)

    if task is not None:
        headings = rf"^## {re.escape(task)}\n(.*?)(?=^## |\Z)"
        sections = re.findall(headings, markdown, re.MULTILINE | re.DOTALL)
        if len(sections) != 1:
            raise ValueError(f"Expected one heading '{task}' in {page.name}.")
        (markdown,) = sections

    # A text block immediately after a shell block is its expected stdout.
    blocks = re.findall(
        r"^```sh\n(.*?)^```(?:\n+```text\n(.*?)^```)?$", markdown, re.MULTILINE | re.DOTALL
    )
    # A layout edit that separates the two blocks would silently skip the comparison.
    fences = re.findall(r"^[ \t]*```(sh|text)\b", markdown, re.MULTILINE)
    if len(blocks) != fences.count("sh"):
        raise ValueError(f"Use plain, unindented 'sh' fences for commands in {page.name}.")
    if sum(bool(output) for _, output in blocks) != fences.count("text"):
        raise ValueError(f"Use a 'text' transcript directly after its command in {page.name}.")
    if not blocks:
        raise ValueError(f"No commands found in {page.name}.")

    steps = [f"echo 'Running {page.name}'"]
    for number, (command, output) in enumerate(blocks, start=1):
        if output:
            expected = f"{page.stem}-{number}.expected"
            (work / expected).write_text(output, encoding="utf-8")
            steps.append(f"{{\n{command}}} > actual\ncat actual\ndiff -u {expected} actual")
        else:
            steps.append(command)
    return "\n".join(steps)


def reader_bin(directory: Path) -> Path:
    """Let both documented command names use the interpreter that started this check."""
    directory.mkdir()
    launcher = f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n'
    for name in ("python", "python3"):
        command = directory / name
        command.write_text(launcher, encoding="utf-8")
        command.chmod(0o700)
    return directory


def worker_env(bin_dir: Path) -> dict[str, str]:
    # Keep the reader's installer configuration while excluding checkout imports and API keys.
    env = os.environ.copy()
    for key in ("PYTHONHOME", "PYTHONPATH", "OPENAI_API_KEY"):
        env.pop(key, None)
    env["PATH"] = os.pathsep.join([str(bin_dir), env["PATH"]])
    return env


def check(page: str, work: Path, bin_dir: Path, source: Path, task: str | None = None) -> None:
    subprocess.run(
        ["sh", "-eu"],
        input=stage(GUIDES / f"{page}.md", work, task),
        cwd=work,
        env={**worker_env(bin_dir), "SDK_SOURCE": str(source)},
        text=True,
        check=True,
    )


def fresh_app(path: Path) -> Path:
    subprocess.run([sys.executable, "-I", "-m", "venv", path], check=True)
    return path / "bin"


def inspect_agent(bin_dir: Path, work: Path, *, installed: bool = False) -> None:
    probe = Path(__file__).resolve().with_name("check_downloaded_agent.py")
    flags = ["--installed"] if installed else []
    subprocess.run(
        [bin_dir / "python", "-I", probe, *flags], cwd=work, env=worker_env(bin_dir), check=True
    )


def check_lost_receipt(shop: Path, decision: str, expected_debits: list[str]) -> None:
    import sqlite3

    order = shop / f"lost-receipt-{decision}"

    def step(
        worker: str, action: str, stdout: int = subprocess.PIPE
    ) -> subprocess.CompletedProcess[str]:
        bin_dir = shop / f"worker-{worker}" / "bin"
        return subprocess.run(
            [bin_dir / "python", "-u", "-E", "order.py", action, order],
            cwd=shop,
            env=worker_env(bin_dir),
            text=True,
            stdout=stdout,
            stderr=subprocess.PIPE,
        )

    step("b", "start").check_returncode()
    step("b", "approve-address").check_returncode()
    pending = order / "pending.json"
    before_decision = pending.read_bytes()

    # A already has the local order. B must stop before dispatch.
    ledger = order / "payments.txt"
    with closing(sqlite3.connect(order / "worker.sqlite3")) as worker_a:
        worker_a.execute("BEGIN IMMEDIATE")
        busy = step("b", "approve-refund")
        if busy.returncode == 0 or "Couldn't claim" not in busy.stderr or ledger.exists():
            raise RuntimeError(f"Worker B didn't leave the claimed order alone. {busy.stderr}")

    # The supervisor decides, but no one sees the receipt.
    read, write = os.pipe()
    os.close(read)
    try:
        interrupted = step("a", decision, write)
    finally:
        os.close(write)
    if "BrokenPipeError" not in interrupted.stderr or pending.exists():
        raise RuntimeError(
            f"Worker A didn't file the decision before printing. {interrupted.stderr}"
        )

    # Worker B still has its copy of the proposal. Could it pay now?
    pending.write_bytes(before_decision)
    replay = step("b", "approve-refund")
    debits = ledger.read_text().splitlines() if ledger.exists() else []
    record = "payments.txt" if expected_debits else "decision.txt"
    if replay.returncode == 0 or record not in replay.stderr or debits != expected_debits:
        raise RuntimeError(f"Worker B retried {decision}. Ledger {debits}. {replay.stderr}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release", nargs="?", type=Path, help="A trusted SDK release ZIP file.")
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        shop = Path(directory) / "shop"
        shop.mkdir()
        source = Path(directory) / "release"
        current = reader_bin(Path(directory) / "reader-bin")
        if args.release:
            try:
                with ZipFile(args.release) as archive:
                    archive.extractall(source)
            except (OSError, BadZipFile) as exc:
                parser.error(f"Cannot extract {args.release} ({exc}).")
            roots = [
                p.parent
                for p in source.glob("*/pyproject.toml")
                if (p.parent / "examples/plugins").is_dir()
            ]
            if len(roots) != 1:
                parser.error("Expected one SDK source directory containing examples/plugins.")
            source = roots[0]

        check("index", shop, current, source, "Try it with just the SDK")
        inspect_agent(current, shop)
        if args.release:
            receipt_app = fresh_app(Path(directory) / "receipt")
            check("index", source, receipt_app, source, "Install the receipt formatter")
            inspect_agent(receipt_app, shop, installed=True)
            # Keep its installed SDK and try the existing-app instructions from that point.
            subprocess.run(
                [
                    receipt_app / "python",
                    "-I",
                    "-m",
                    "pip",
                    "uninstall",
                    "-y",
                    "example-receipt-style",
                ],
                cwd=shop,
                env=worker_env(receipt_app),
                check=True,
            )
            check("packages", source, receipt_app, source, "Install in an existing app")
            inspect_agent(receipt_app, shop, installed=True)
            check("review_a_tool", source, fresh_app(Path(directory) / "finance"), source)
            check("authoring", source, receipt_app, source, "Stop a transfer or an email")
            check("protected_replies", source, fresh_app(Path(directory) / "pickup"), source)
            check("cache", source, fresh_app(Path(directory) / "catalog"), source)
            check(
                "packages",
                source,
                fresh_app(Path(directory) / "conflict"),
                source,
                "Resolve a conflict between two packages",
            )
            check("refund_review", shop, current, source)
            check_lost_receipt(shop, "decline-refund", [])
            check_lost_receipt(shop, "approve-refund", ["1850"])
