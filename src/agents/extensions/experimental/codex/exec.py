from __future__ import annotations

import asyncio
import contextlib
import os
import platform
import shutil
import sys
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import Path

from agents.exceptions import UserError

from .thread_options import ApprovalMode, ModelReasoningEffort, SandboxMode, WebSearchMode

_INTERNAL_ORIGINATOR_ENV = "CODEX_INTERNAL_ORIGINATOR_OVERRIDE"
_TYPESCRIPT_SDK_ORIGINATOR = "codex_sdk_ts"
_SUBPROCESS_STREAM_LIMIT_ENV_VAR = "OPENAI_AGENTS_CODEX_SUBPROCESS_STREAM_LIMIT_BYTES"
_DEFAULT_SUBPROCESS_STREAM_LIMIT_BYTES = 8 * 1024 * 1024
_MIN_SUBPROCESS_STREAM_LIMIT_BYTES = 64 * 1024
_MAX_SUBPROCESS_STREAM_LIMIT_BYTES = 64 * 1024 * 1024
_TASKKILL_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class CodexExecArgs:
    input: str
    base_url: str | None = None
    api_key: str | None = None
    thread_id: str | None = None
    images: list[str] | None = None
    model: str | None = None
    sandbox_mode: SandboxMode | None = None
    working_directory: str | None = None
    additional_directories: list[str] | None = None
    skip_git_repo_check: bool | None = None
    output_schema_file: str | None = None
    model_reasoning_effort: ModelReasoningEffort | None = None
    signal: asyncio.Event | None = None
    idle_timeout_seconds: float | None = None
    network_access_enabled: bool | None = None
    web_search_mode: WebSearchMode | None = None
    web_search_enabled: bool | None = None
    approval_policy: ApprovalMode | None = None


class CodexExec:
    def __init__(
        self,
        *,
        executable_path: str | None = None,
        env: dict[str, str] | None = None,
        subprocess_stream_limit_bytes: int | None = None,
    ) -> None:
        self._executable_path = executable_path or find_codex_path()
        self._env_override = env
        self._subprocess_stream_limit_bytes = _resolve_subprocess_stream_limit_bytes(
            subprocess_stream_limit_bytes
        )

    async def run(self, args: CodexExecArgs) -> AsyncGenerator[str, None]:
        # Build the CLI args for `codex exec --experimental-json`.
        command_args: list[str] = ["exec", "--experimental-json"]

        if args.model:
            command_args.extend(["--model", args.model])

        if args.sandbox_mode:
            command_args.extend(["--sandbox", args.sandbox_mode])

        if args.working_directory:
            command_args.extend(["--cd", args.working_directory])

        if args.additional_directories:
            for directory in args.additional_directories:
                command_args.extend(["--add-dir", directory])

        if args.skip_git_repo_check:
            command_args.append("--skip-git-repo-check")

        if args.output_schema_file:
            command_args.extend(["--output-schema", args.output_schema_file])

        if args.model_reasoning_effort:
            command_args.extend(
                ["--config", f'model_reasoning_effort="{args.model_reasoning_effort}"']
            )

        if args.network_access_enabled is not None:
            command_args.extend(
                [
                    "--config",
                    f"sandbox_workspace_write.network_access={str(args.network_access_enabled).lower()}",
                ]
            )

        if args.web_search_mode:
            command_args.extend(["--config", f'web_search="{args.web_search_mode}"'])
        elif args.web_search_enabled is True:
            command_args.extend(["--config", 'web_search="live"'])
        elif args.web_search_enabled is False:
            command_args.extend(["--config", 'web_search="disabled"'])

        if args.approval_policy:
            command_args.extend(["--config", f'approval_policy="{args.approval_policy}"'])

        if args.thread_id:
            command_args.append("resume")

        if args.images:
            for image in args.images:
                command_args.extend(["--image", image])

        if args.thread_id:
            command_args.extend(["--", args.thread_id])

        # Codex CLI expects a prompt argument; "-" tells it to read from stdin.
        command_args.append("-")

        env = self._build_env(args)

        process = await asyncio.create_subprocess_exec(
            self._executable_path,
            *command_args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # Codex emits one JSON event per line; large tool outputs can exceed asyncio's
            # default 64 KiB readline limit.
            limit=self._subprocess_stream_limit_bytes,
            env=env,
        )

        stderr_chunks: list[bytes] = []

        async def _drain_stderr() -> None:
            # Preserve stderr for error reporting without blocking stdout reads.
            if process.stderr is None:
                return
            while True:
                chunk = await process.stderr.read(1024)
                if not chunk:
                    break
                stderr_chunks.append(chunk)

        windows_batch = sys.platform == "win32" and Path(self._executable_path).suffix.lower() in (
            ".cmd",
            ".bat",
        )
        tree_stop: asyncio.Task[None] | None = None

        def _stop(*, kill: bool = False) -> None:
            nonlocal tree_stop
            if process.returncode is not None:
                return
            if windows_batch:
                # Overlapping stops must not kill the launcher before taskkill walks its tree.
                if tree_stop is None:
                    tree_stop = asyncio.create_task(_stop_windows_batch(process))
            elif kill:
                process.kill()
            else:
                process.terminate()

        async def _watch_signal(signal: asyncio.Event) -> None:
            await signal.wait()
            with contextlib.suppress(ProcessLookupError):
                _stop()
            # Keep reading the CLI's final output until it exits. Process.wait() itself
            # can depend on inherited pipes closing, even after returncode is set.
            if tree_stop is not None:
                await asyncio.shield(tree_stop)
            while process.returncode is None:  # noqa: ASYNC110 - No independent exit event.
                await asyncio.sleep(0.01)
            await _disconnect_pipes(process, drain=True)

        async def _read_stdout_line() -> bytes:
            if args.idle_timeout_seconds is None:
                return await stdout.readline()

            read_task: asyncio.Task[bytes] = asyncio.create_task(stdout.readline())
            try:
                done, _ = await asyncio.wait(
                    {read_task},
                    timeout=args.idle_timeout_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if read_task in done:
                    return read_task.result()

                if args.signal is not None:
                    args.signal.set()
                with contextlib.suppress(ProcessLookupError):
                    _stop()

                raise RuntimeError(f"Codex stream idle for {args.idle_timeout_seconds} seconds.")
            finally:
                if not read_task.done():
                    read_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await read_task

        cancel_task: asyncio.Task[None] | None = None
        stderr_task = asyncio.create_task(_drain_stderr())
        try:
            if process.stdin is None:
                raise RuntimeError("Codex subprocess has no stdin")
            if process.stdout is None:
                raise RuntimeError("Codex subprocess has no stdout")
            stdout = process.stdout
            process.stdin.write(args.input.encode("utf-8"))
            await process.stdin.drain()
            process.stdin.close()

            if args.signal is not None:
                cancel_task = asyncio.create_task(_watch_signal(args.signal))

            while True:
                line = await _read_stdout_line()
                if not line:
                    break
                yield line.decode("utf-8").rstrip("\n")

            await process.wait()
            await stderr_task
            # EOF can win the race with the signal watcher while stdin is still flushing.
            _abort_stdin(process)
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                _stop(kill=True)
            await asyncio.shield(_discard_process(process, stderr_task, tree_stop))
            raise
        finally:
            if cancel_task is not None:
                cancel_task.cancel()
                await asyncio.gather(cancel_task, return_exceptions=True)
            if tree_stop is not None:
                await asyncio.shield(tree_stop)

        if process.returncode not in (0, None):
            stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
            raise RuntimeError(f"Codex exec exited with code {process.returncode}: {stderr_text}")

    def _build_env(self, args: CodexExecArgs) -> dict[str, str]:
        # Respect env overrides when provided; otherwise copy from os.environ.
        env: dict[str, str] = {}
        if self._env_override is not None:
            env.update(self._env_override)
        else:
            env.update({key: value for key, value in os.environ.items() if value is not None})

        # Preserve originator metadata used by the CLI.
        if _INTERNAL_ORIGINATOR_ENV not in env:
            env[_INTERNAL_ORIGINATOR_ENV] = _TYPESCRIPT_SDK_ORIGINATOR

        if args.base_url:
            env["OPENAI_BASE_URL"] = args.base_url
        if args.api_key:
            env["CODEX_API_KEY"] = args.api_key

        return env


def _abort_stdin(process: asyncio.subprocess.Process) -> None:
    # close() can leave a partial prompt queued behind an inherited stdin reader.
    stdin = process.stdin
    if stdin is not None and (not stdin.is_closing() or stdin.transport.get_write_buffer_size()):
        stdin.transport.abort()


async def _disconnect_pipes(process: asyncio.subprocess.Process, *, drain: bool) -> None:
    _abort_stdin(process)
    # asyncio's Process exposes no public method to close its read pipes.
    transport: asyncio.SubprocessTransport | None = getattr(process, "_transport", None)
    if transport is None:
        return
    pipes = [pipe for fd in (1, 2) if (pipe := transport.get_pipe_transport(fd))]
    if drain:
        # Let pending callbacks deliver final CLI output, which may pause a reader.
        # Give paused pipes one more chance to deliver data without waiting for EOF.
        await asyncio.sleep(0.01)
        # Unix pipes on Python 3.10 support resume_reading() but not is_reading().
        for pipe in pipes:
            if isinstance(pipe, asyncio.ReadTransport) and not pipe.is_closing():
                pipe.resume_reading()
        await asyncio.sleep(0.01)
    for pipe in pipes:
        pipe.close()


async def _discard_process(
    process: asyncio.subprocess.Process,
    stderr_task: asyncio.Task[None],
    tree_stop: asyncio.Task[None] | None,
) -> None:
    try:
        # Let taskkill find the Windows launcher's children before we disconnect its pipes.
        if tree_stop is not None:
            await tree_stop
    finally:
        await _disconnect_pipes(process, drain=False)
        stderr_task.cancel()
        await asyncio.gather(stderr_task, return_exceptions=True)
        await process.wait()


async def _stop_windows_batch(process: asyncio.subprocess.Process) -> None:
    # Keep the process (and its Windows handle) alive while taskkill looks up the PID.
    # Use an absolute path because Windows searches the working directory before System32.
    taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
    try:
        killer = await asyncio.create_subprocess_exec(
            taskkill,
            "/PID",
            str(process.pid),
            "/T",
            "/F",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(killer.wait(), timeout=_TASKKILL_TIMEOUT_SECONDS)
        finally:
            if killer.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    killer.kill()
                await killer.wait()
    except (OSError, asyncio.TimeoutError):
        # If taskkill fails or times out, let the finally block try stopping the launcher directly.
        pass
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()


def _platform_target_triple() -> str:
    # Map the running platform to the vendor layout used in Codex releases.
    system = sys.platform
    arch = platform.machine().lower()

    if system.startswith("linux"):
        if arch in {"x86_64", "amd64"}:
            return "x86_64-unknown-linux-musl"
        if arch in {"aarch64", "arm64"}:
            return "aarch64-unknown-linux-musl"
    if system == "darwin":
        if arch in {"x86_64", "amd64"}:
            return "x86_64-apple-darwin"
        if arch in {"arm64", "aarch64"}:
            return "aarch64-apple-darwin"
    if system in {"win32", "cygwin"}:
        if arch in {"x86_64", "amd64"}:
            return "x86_64-pc-windows-msvc"
        if arch in {"arm64", "aarch64"}:
            return "aarch64-pc-windows-msvc"

    raise RuntimeError(f"Unsupported platform: {system} ({arch})")


def find_codex_path() -> str:
    # Resolution order: CODEX_PATH env, PATH lookup, bundled vendor binary.
    path_override = os.environ.get("CODEX_PATH")
    if path_override:
        return path_override

    which_path = shutil.which("codex")
    if which_path:
        return which_path

    target_triple = _platform_target_triple()
    vendor_root = Path(__file__).resolve().parent.parent.parent / "vendor"
    arch_root = vendor_root / target_triple
    binary_name = "codex.exe" if sys.platform.startswith("win") else "codex"
    binary_path = arch_root / "codex" / binary_name
    return str(binary_path)


def _resolve_subprocess_stream_limit_bytes(explicit_value: int | None) -> int:
    if explicit_value is not None:
        return _validate_subprocess_stream_limit_bytes(explicit_value)

    env_value = os.environ.get(_SUBPROCESS_STREAM_LIMIT_ENV_VAR)
    if env_value is None:
        return _DEFAULT_SUBPROCESS_STREAM_LIMIT_BYTES

    try:
        parsed = int(env_value)
    except ValueError as exc:
        raise UserError(
            f"{_SUBPROCESS_STREAM_LIMIT_ENV_VAR} must be an integer number of bytes."
        ) from exc
    return _validate_subprocess_stream_limit_bytes(parsed)


def _validate_subprocess_stream_limit_bytes(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise UserError("codex_subprocess_stream_limit_bytes must be an integer number of bytes.")
    if value < _MIN_SUBPROCESS_STREAM_LIMIT_BYTES or value > _MAX_SUBPROCESS_STREAM_LIMIT_BYTES:
        raise UserError(
            "codex_subprocess_stream_limit_bytes must be between "
            f"{_MIN_SUBPROCESS_STREAM_LIMIT_BYTES} and {_MAX_SUBPROCESS_STREAM_LIMIT_BYTES} bytes."
        )
    return value
