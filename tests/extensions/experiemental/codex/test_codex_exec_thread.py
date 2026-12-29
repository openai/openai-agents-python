from __future__ import annotations

import asyncio
import contextlib
import importlib
import inspect
import json
import os
import socket
import sys
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agents.exceptions import UserError
from agents.extensions.experimental.codex import Usage
from agents.extensions.experimental.codex.codex import Codex, _normalize_env
from agents.extensions.experimental.codex.codex_options import CodexOptions, coerce_codex_options
from agents.extensions.experimental.codex.exec import CodexExec
from agents.extensions.experimental.codex.output_schema_file import (
    OutputSchemaFile,
    create_output_schema_file,
)
from agents.extensions.experimental.codex.thread import Thread, _normalize_input
from agents.extensions.experimental.codex.thread_options import ThreadOptions, coerce_thread_options
from agents.extensions.experimental.codex.turn_options import TurnOptions

exec_module = importlib.import_module("agents.extensions.experimental.codex.exec")
thread_module = importlib.import_module("agents.extensions.experimental.codex.thread")
output_schema_module = importlib.import_module(
    "agents.extensions.experimental.codex.output_schema_file"
)


class FakeStdin:
    def __init__(self) -> None:
        self.buffer = b""
        self.closed = False

    def write(self, data: bytes) -> None:
        self.buffer += data

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return self.closed

    @property
    def transport(self) -> FakeStdin:
        return self

    def get_write_buffer_size(self) -> int:
        return 0

    def abort(self) -> None:
        self.close()

    def close(self) -> None:
        self.closed = True


class FakeStdout:
    def __init__(self, lines: list[str]) -> None:
        self._lines = [line.encode("utf-8") for line in lines]

    async def readline(self) -> bytes:
        if not self._lines:
            return b""
        return self._lines.pop(0)

    async def read(self, _size: int) -> bytes:
        if not self._lines:
            return b""
        return self._lines.pop(0)


class FakeStderr:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    async def read(self, _size: int) -> bytes:
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


class FakeProcess:
    def __init__(
        self,
        stdout_lines: list[str],
        stderr_chunks: list[bytes] | None = None,
        *,
        returncode: int | None = 0,
        stdin_present: bool = True,
        stdout_present: bool = True,
        stderr_present: bool = True,
    ) -> None:
        self.stdin = FakeStdin() if stdin_present else None
        self.stdout = FakeStdout(stdout_lines) if stdout_present else None
        self.stderr = FakeStderr(stderr_chunks or []) if stderr_present else None
        self.returncode = returncode
        self.killed = False
        self.terminated = False

    async def wait(self) -> None:
        if self.returncode is None:
            self.returncode = 0

    def kill(self) -> None:
        self.killed = True

    def terminate(self) -> None:
        self.terminated = True


class FakeExec:
    def __init__(self, events: list[Any], delay: float = 0.0) -> None:
        self.events = events
        self.delay = delay
        self.last_args: Any = None

    async def run(self, args: Any):
        self.last_args = args
        for event in self.events:
            if self.delay:
                await asyncio.sleep(self.delay)
            payload = event if isinstance(event, str) else json.dumps(event)
            yield payload


def test_output_schema_file_none_schema() -> None:
    result = create_output_schema_file(None)
    assert result.schema_path is None
    result.cleanup()


def test_output_schema_file_rejects_non_object() -> None:
    with pytest.raises(UserError, match="output_schema must be a plain JSON object"):
        create_output_schema_file(cast(Any, ["not", "an", "object"]))


def test_output_schema_file_creates_and_cleans() -> None:
    schema = {"type": "object", "properties": {"foo": {"type": "string"}}}
    result = create_output_schema_file(schema)
    assert result.schema_path is not None
    with open(result.schema_path, encoding="utf-8") as handle:
        assert json.load(handle) == schema
    result.cleanup()
    assert not os.path.exists(result.schema_path)


def test_output_schema_file_cleanup_swallows_rmtree_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = {"type": "object"}
    called = False

    def bad_rmtree(_path: str, ignore_errors: bool = True) -> None:
        nonlocal called
        called = True
        raise OSError("boom")

    monkeypatch.setattr(output_schema_module.shutil, "rmtree", bad_rmtree)

    result = create_output_schema_file(schema)
    result.cleanup()

    assert called is True


def test_output_schema_file_cleanup_on_write_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = {"type": "object"}
    cleanup_called = False

    def bad_dump(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("boom")

    def fake_rmtree(_path: str, ignore_errors: bool = True) -> None:
        nonlocal cleanup_called
        cleanup_called = True

    monkeypatch.setattr(output_schema_module.json, "dump", bad_dump)
    monkeypatch.setattr(output_schema_module.shutil, "rmtree", fake_rmtree)

    with pytest.raises(RuntimeError, match="boom"):
        create_output_schema_file(schema)

    assert cleanup_called is True


def test_normalize_input_merges_text_and_images() -> None:
    prompt, images = _normalize_input(
        [
            {"type": "text", "text": "first"},
            {"type": "local_image", "path": "/tmp/a.png"},
            {"type": "text", "text": "second"},
            {"type": "local_image", "path": ""},
        ]
    )
    assert prompt == "first\n\nsecond"
    assert images == ["/tmp/a.png"]


def test_normalize_env_stringifies_values() -> None:
    env = _normalize_env(CodexOptions(env=cast(dict[str, str], {"FOO": 1, 2: "bar"})))
    assert env == {"FOO": "1", "2": "bar"}


def test_coerce_codex_options_rejects_unknown_fields() -> None:
    with pytest.raises(UserError, match="Unknown CodexOptions field"):
        coerce_codex_options({"unknown": "value"})


def test_coerce_thread_options_rejects_unknown_fields() -> None:
    with pytest.raises(UserError, match="Unknown ThreadOptions field"):
        coerce_thread_options({"unknown": "value"})


def test_coerce_thread_options_rejects_non_mapping() -> None:
    with pytest.raises(UserError, match="ThreadOptions must be a ThreadOptions or a mapping"):
        coerce_thread_options(cast(Any, ["model", "gpt"]))


def test_codex_start_and_resume_thread() -> None:
    codex = Codex(CodexOptions(codex_path_override="/bin/codex"))
    thread = codex.start_thread({"model": "gpt"})
    assert thread.id is None
    resumed = codex.resume_thread("thread-1", {"model": "gpt"})
    assert resumed.id == "thread-1"


def test_codex_init_accepts_mapping_options() -> None:
    codex = Codex({"codex_path_override": "/bin/codex"})
    assert codex._exec._executable_path == "/bin/codex"


def test_codex_init_accepts_kwargs() -> None:
    codex = Codex(codex_path_override="/bin/codex", base_url="https://example.com")
    assert codex._exec._executable_path == "/bin/codex"
    assert codex._options.base_url == "https://example.com"


def test_codex_init_accepts_stream_limit_kwarg() -> None:
    codex = Codex(codex_path_override="/bin/codex", codex_subprocess_stream_limit_bytes=123456)
    assert codex._exec._subprocess_stream_limit_bytes == 123456


def test_codex_init_rejects_options_and_kwargs() -> None:
    with pytest.raises(UserError, match="Codex options must be provided"):
        Codex(  # type: ignore[call-overload]
            cast(Any, CodexOptions()), codex_path_override="/bin/codex"
        )


def test_codex_init_kw_matches_codex_options() -> None:
    signature = inspect.signature(Codex.__init__)
    kw_only = [
        param.name
        for param in signature.parameters.values()
        if param.kind == inspect.Parameter.KEYWORD_ONLY
    ]
    option_fields = [field.name for field in fields(CodexOptions)]
    assert kw_only == option_fields


def test_codex_exec_stream_limit_uses_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(exec_module._SUBPROCESS_STREAM_LIMIT_ENV_VAR, "131072")
    exec_client = exec_module.CodexExec(executable_path="/bin/codex")
    assert exec_client._subprocess_stream_limit_bytes == 131072


def test_codex_exec_stream_limit_explicit_overrides_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(exec_module._SUBPROCESS_STREAM_LIMIT_ENV_VAR, "262144")
    exec_client = exec_module.CodexExec(
        executable_path="/bin/codex",
        subprocess_stream_limit_bytes=524288,
    )
    assert exec_client._subprocess_stream_limit_bytes == 524288


def test_codex_exec_stream_limit_rejects_invalid_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(exec_module._SUBPROCESS_STREAM_LIMIT_ENV_VAR, "not-a-number")
    with pytest.raises(UserError, match=exec_module._SUBPROCESS_STREAM_LIMIT_ENV_VAR):
        _ = exec_module.CodexExec(executable_path="/bin/codex")


def test_codex_exec_stream_limit_rejects_out_of_range_value() -> None:
    with pytest.raises(UserError, match="must be between"):
        _ = exec_module.CodexExec(
            executable_path="/bin/codex",
            subprocess_stream_limit_bytes=1024,
        )


@pytest.mark.asyncio
async def test_codex_exec_run_builds_command_args_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    process = FakeProcess(stdout_lines=["line-1\n", "line-2\n"])

    async def fake_create_subprocess_exec(*args: Any, **kwargs: Any) -> FakeProcess:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return process

    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    exec_client = exec_module.CodexExec(executable_path="/bin/codex", env={"FOO": "bar"})
    args = exec_module.CodexExecArgs(
        input="hello",
        base_url="https://example.com",
        api_key="api-key",
        thread_id="thread-123",
        images=["/tmp/img.png"],
        model="gpt-4.1-mini",
        sandbox_mode="read-only",
        working_directory="/work",
        additional_directories=["/extra-a", "/extra-b"],
        skip_git_repo_check=True,
        output_schema_file="/tmp/schema.json",
        model_reasoning_effort="high",
        network_access_enabled=True,
        web_search_mode="live",
        approval_policy="on-request",
    )

    output = [line async for line in exec_client.run(args)]

    assert output == ["line-1", "line-2"]
    assert process.stdin is not None
    assert process.stdin.buffer == b"hello"
    assert process.stdin.closed is True

    assert captured["args"][0] == "/bin/codex"
    assert list(captured["args"][1:]) == [
        "exec",
        "--experimental-json",
        "--model",
        "gpt-4.1-mini",
        "--sandbox",
        "read-only",
        "--cd",
        "/work",
        "--add-dir",
        "/extra-a",
        "--add-dir",
        "/extra-b",
        "--skip-git-repo-check",
        "--output-schema",
        "/tmp/schema.json",
        "--config",
        'model_reasoning_effort="high"',
        "--config",
        "sandbox_workspace_write.network_access=true",
        "--config",
        'web_search="live"',
        "--config",
        'approval_policy="on-request"',
        "resume",
        "--image",
        "/tmp/img.png",
        "--",
        "thread-123",
        "-",
    ]

    env = captured["kwargs"]["env"]
    assert env["FOO"] == "bar"
    assert env[exec_module._INTERNAL_ORIGINATOR_ENV] == exec_module._TYPESCRIPT_SDK_ORIGINATOR
    assert env["OPENAI_BASE_URL"] == "https://example.com"
    assert env["CODEX_API_KEY"] == "api-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("images", [None, ["/tmp/img.png"]], ids=["no-images", "with-image"])
async def test_codex_exec_run_treats_option_like_thread_id_as_positional(
    monkeypatch: pytest.MonkeyPatch, images: list[str] | None
) -> None:
    captured_args: tuple[Any, ...] = ()

    async def fake_create_subprocess_exec(*args: Any, **_kwargs: Any) -> FakeProcess:
        nonlocal captured_args
        captured_args = args
        return FakeProcess(stdout_lines=[])

    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    exec_client = exec_module.CodexExec(executable_path="/bin/codex")
    args = exec_module.CodexExecArgs(input="hello", thread_id="--thread-option", images=images)

    _ = [line async for line in exec_client.run(args)]

    expected_args = ["/bin/codex", "exec", "--experimental-json", "resume"]
    if images:
        expected_args.extend(["--image", images[0]])
    expected_args.extend(["--", "--thread-option", "-"])

    assert captured_args == tuple(expected_args)


@pytest.mark.asyncio
async def test_codex_exec_run_handles_large_single_line_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    large_payload = "x" * (2**16 + 1)

    class StreamReaderProcess:
        def __init__(self, *, line: str, limit: int) -> None:
            self.stdin = FakeStdin()
            self.stdout = asyncio.StreamReader(limit=limit)
            self.stdout.feed_data(f"{line}\n".encode())
            self.stdout.feed_eof()
            self.stderr = FakeStderr([])
            self.returncode: int | None = 0
            self.killed = False
            self.terminated = False

        async def wait(self) -> None:
            if self.returncode is None:
                self.returncode = 0

        def kill(self) -> None:
            self.killed = True

        def terminate(self) -> None:
            self.terminated = True

    async def fake_create_subprocess_exec(*_args: Any, **kwargs: Any) -> StreamReaderProcess:
        captured["kwargs"] = kwargs
        return StreamReaderProcess(line=large_payload, limit=kwargs["limit"])

    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    exec_client = exec_module.CodexExec(executable_path="/bin/codex")
    output = [line async for line in exec_client.run(exec_module.CodexExecArgs(input="hello"))]

    assert output == [large_payload]
    assert captured["kwargs"]["limit"] == exec_module._DEFAULT_SUBPROCESS_STREAM_LIMIT_BYTES


@pytest.mark.asyncio
async def test_codex_exec_run_disconnects_backpressured_stdout_before_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stderr_eof = asyncio.Event()
    stdout_closed = asyncio.Event()

    class BlockingStderr:
        async def read(self, _size: int) -> bytes:
            await stderr_eof.wait()
            return b""

    class Transport:
        # A paused read pipe prevents wait() from finishing until the pipe is released.
        def get_pipe_transport(self, fd: int) -> Any:
            return SimpleNamespace(close=stdout_closed.set if fd == 1 else stderr_eof.set)

    class LiveProcess:
        def __init__(self) -> None:
            self.stdin = FakeStdin()
            self._transport = Transport()
            self.stdout = FakeStdout(["line", "unread"])
            self.stderr = BlockingStderr()
            self.returncode: int | None = None
            self.killed = False
            self.wait_called = False

        async def wait(self) -> None:
            self.wait_called = True
            await stdout_closed.wait()
            self.returncode = -9

        def kill(self) -> None:
            self.killed = True

        def terminate(self) -> None:
            raise AssertionError("terminate() should not be used when the stream is closed")

    process = LiveProcess()

    async def fake_create_subprocess_exec(*_args: Any, **_kwargs: Any) -> LiveProcess:
        return process

    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    exec_client = exec_module.CodexExec(executable_path="/bin/codex")
    stream = exec_client.run(exec_module.CodexExecArgs(input="hello"))

    assert await anext(stream) == "line"
    close_task = asyncio.create_task(stream.aclose())
    await asyncio.sleep(0)
    killed_before_stderr_eof = process.killed
    stderr_eof.set()
    await asyncio.wait_for(close_task, timeout=1)

    assert killed_before_stderr_eof is True
    assert stdout_closed.is_set()
    assert process.wait_called is True
    assert process.returncode == -9


@pytest.mark.asyncio
async def test_codex_exec_run_cancels_pending_timeout_read_before_killing_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_started = asyncio.Event()
    readline_cancelled = asyncio.Event()

    class BlockingStdout:
        async def readline(self) -> bytes:
            read_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                readline_cancelled.set()
                raise
            raise AssertionError("readline unexpectedly completed")

    class LiveProcess:
        def __init__(self) -> None:
            self.stdin = FakeStdin()
            self.stdout = BlockingStdout()
            self.stderr = FakeStderr([])
            self.returncode: int | None = None
            self.killed = False

        async def wait(self) -> None:
            self.returncode = -9

        def kill(self) -> None:
            assert readline_cancelled.is_set()
            self.killed = True

        def terminate(self) -> None:
            raise AssertionError("terminate() should not be used before the idle timeout")

    process = LiveProcess()

    async def fake_create_subprocess_exec(*_args: Any, **_kwargs: Any) -> LiveProcess:
        return process

    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    exec_client = exec_module.CodexExec(executable_path="/bin/codex")
    stream = exec_client.run(exec_module.CodexExecArgs(input="hello", idle_timeout_seconds=60))
    read_task = asyncio.create_task(anext(stream))
    await read_started.wait()
    read_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await read_task

    assert readline_cancelled.is_set()
    assert process.killed is True
    assert process.returncode == -9


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "expected_config"),
    [
        (True, 'web_search="live"'),
        (False, 'web_search="disabled"'),
    ],
)
async def test_codex_exec_run_web_search_enabled_flags(
    monkeypatch: pytest.MonkeyPatch, enabled: bool, expected_config: str
) -> None:
    captured: dict[str, Any] = {}
    process = FakeProcess(stdout_lines=[])

    async def fake_create_subprocess_exec(*args: Any, **kwargs: Any) -> FakeProcess:
        captured["args"] = args
        return process

    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    exec_client = exec_module.CodexExec(executable_path="/bin/codex")
    args = exec_module.CodexExecArgs(input="hello", web_search_enabled=enabled)

    _ = [line async for line in exec_client.run(args)]
    command_args = list(captured["args"][1:])
    assert "--config" in command_args
    assert expected_config in command_args


@pytest.mark.asyncio
@pytest.mark.parametrize("stderr_text", ["bad", "找不到命令"])
async def test_codex_exec_run_raises_on_non_zero_exit(
    monkeypatch: pytest.MonkeyPatch, stderr_text: str
) -> None:
    process = FakeProcess(
        stdout_lines=[], stderr_chunks=[stderr_text.encode("utf-8")], returncode=2
    )

    async def fake_create_subprocess_exec(*args: Any, **kwargs: Any) -> FakeProcess:
        return process

    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    exec_client = exec_module.CodexExec(executable_path="/bin/codex")
    args = exec_module.CodexExecArgs(input="hello")

    with pytest.raises(RuntimeError) as exc_info:
        async for _ in exec_client.run(args):
            pass

    assert str(exc_info.value) == f"Codex exec exited with code 2: {stderr_text}"


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_codex_thread_preserves_exit_error_with_non_utf8_stderr(
    monkeypatch: pytest.MonkeyPatch, streamed: bool
) -> None:
    # Captured Windows CP950 diagnostic from the npm Codex shim in issue #5185.
    stderr = (
        b"'\"node\"' \xa4\xa3\xacO\xa4\xba\xb3\xa1\xa9\xce\xa5~\xb3\xa1\xa9R\xa5O"
        b"\xa1B\xa5i\xb0\xf5\xa6\xe6\xaa\xba\xb5{\xa6\xa1\xa9\xce\xa7\xe5\xa6\xb8\xc0\xc9\xa1C\r\n"
    )
    process = FakeProcess(stdout_lines=[], stderr_chunks=[stderr], returncode=1)

    async def fake_create_subprocess_exec(*args: Any, **kwargs: Any) -> FakeProcess:
        return process

    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    thread = Codex(codex_path_override="/bin/codex").start_thread()

    with pytest.raises(RuntimeError) as exc_info:
        if streamed:
            result = await thread.run_streamed("hello")
            async for _ in result.events:
                pass
        else:
            await thread.run("hello")

    message = str(exc_info.value)
    assert message.startswith("Codex exec exited with code 1: '\"node\"' ")
    assert "\ufffd" in message
    assert message.endswith("\r\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_point", ["write", "drain"])
async def test_codex_thread_reaps_process_after_prompt_error(
    monkeypatch: pytest.MonkeyPatch, failure_point: str
) -> None:
    error = BrokenPipeError("prompt delivery failed")
    process = FakeProcess(stdout_lines=[], returncode=None)
    assert process.stdin is not None

    def fail_write(_data: bytes) -> None:
        raise error

    async def fail_drain() -> None:
        raise error

    monkeypatch.setattr(
        process.stdin, failure_point, fail_write if failure_point == "write" else fail_drain
    )

    async def create_process(*_args: Any, **_kwargs: Any) -> FakeProcess:
        return process

    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", create_process)
    with pytest.raises(BrokenPipeError) as caught:
        await Codex(codex_path_override="codex").start_thread().run("hello")
    assert caught.value is error
    assert process.killed
    assert process.returncode is not None


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(socket, "recv_fds"), reason="Requires Unix descriptor passing")
@pytest.mark.parametrize("stop", ["prompt", "idle", "signal", "signal-stdin", "cancel", "aclose"])
async def test_stop_codex_with_inherited_pipes(
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
) -> None:
    # Keep copies of the child's pipe ends here, as a descendant could after the CLI exits.
    helper = """
import socket, sys
with socket.socket(fileno=int(sys.argv[1])) as channel:
    socket.send_fds(channel, [b"x"], [0, 1, 2])
    if sys.argv[2] != "prompt":
        if sys.argv[2] == "idle":
            sys.stdin.read()
            sys.exit(0)
        print('{"type":"thread.started","thread_id":"t"}', flush=True)
    channel.recv(1)
"""
    parent, child = socket.socketpair()
    parent.settimeout(10)
    inherited: list[int] = []
    real_exec = asyncio.create_subprocess_exec
    launched = asyncio.Event()
    process: asyncio.subprocess.Process | None = None

    queued = stop in ("signal", "signal-stdin", "aclose")

    async def launch(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        nonlocal process, inherited
        process = await real_exec(
            sys.executable,
            "-I",
            "-c",
            helper,
            str(child.fileno()),
            stop,
            pass_fds=(child.fileno(),),
            **kwargs,
        )
        if queued:
            # Let drain() finish with a partial prompt still queued, regardless of pipe capacity.
            assert process.stdin is not None
            process.stdin.transport.set_write_buffer_limits(high=8 * 1024 * 1024)
        # Pass the descriptors before the SDK starts its idle timer.
        _, inherited, _, _ = await asyncio.to_thread(socket.recv_fds, parent, 1, 3)
        assert len(inherited) == 3
        launched.set()
        return process

    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", launch)
    thread = Codex(codex_path_override=sys.executable).start_thread()
    signal = asyncio.Event()
    turn: asyncio.Future[Any] | None = None
    try:
        if stop == "prompt":
            turn = asyncio.create_task(thread.run("x" * (4 * 1024 * 1024)))
            await asyncio.wait_for(launched.wait(), timeout=10)
            assert process is not None and process.stdin is not None
            assert process.stdin.transport.get_write_buffer_size() > 0
            turn.cancel()
        elif stop == "idle":
            turn = asyncio.create_task(thread.run("hello", TurnOptions(idle_timeout_seconds=0.1)))
        else:
            prompt = "x" * (4 * 1024 * 1024) if queued else "hello"
            stream = await thread.run_streamed(prompt, TurnOptions(signal=signal))
            await asyncio.wait_for(anext(stream.events), timeout=10)
            if queued:
                assert process is not None and process.stdin is not None
                assert process.stdin.is_closing()
                assert process.stdin.transport.get_write_buffer_size() > 0
            if stop == "signal-stdin":
                # Keep only stdin inherited. Resume after stdout reaches EOF.
                os.close(inherited.pop())
                os.close(inherited.pop())
                assert process is not None and process.stdout is not None
                signal.set()
                await asyncio.wait_for(process.stdout.read(), timeout=5)
                # Reset the delivered signal before the consumer observes EOF.
                signal.clear()
                turn = asyncio.ensure_future(anext(stream.events))
            elif stop == "aclose":
                turn = asyncio.ensure_future(stream.events.aclose())
            else:
                turn = asyncio.ensure_future(anext(stream.events))
                # Interrupt the next read after it suspends.
                asyncio.get_running_loop().call_soon(
                    signal.set if stop == "signal" else turn.cancel
                )

        done, _ = await asyncio.wait({turn}, timeout=5)
        assert turn in done, f"{stop} waited for inherited pipes to close"
        if stop == "idle":
            with pytest.raises(RuntimeError, match="Codex stream idle"):
                await turn
        elif stop in ("signal", "signal-stdin"):
            with pytest.raises(RuntimeError, match="Codex exec exited with code"):
                await turn
        elif stop == "aclose":
            await turn
        else:
            with pytest.raises(asyncio.CancelledError):
                await turn
        assert process is not None and process.returncode is not None
        assert process.stdin is not None and process.stdin.is_closing()
        assert process.stdin.transport.get_write_buffer_size() == 0
        assert process.stderr is not None and process.stderr.at_eof()
    finally:
        for fd in inherited:
            os.close(fd)
        parent.close()
        child.close()
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        if turn is not None:
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
        if process is not None:
            await process.wait()


@pytest.mark.asyncio
async def test_late_signal_releases_inherited_stderr_after_codex_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The CLI has exited, but a descendant still holds the stderr writer open.
    stderr = asyncio.StreamReader()
    stderr.feed_data(b"CLI diagnostic")
    pipe = SimpleNamespace(close=stderr.feed_eof)
    exit_observed = asyncio.Event()

    async def wait() -> int:
        # Let the consumer reach the stderr drain before delivering the signal.
        exit_observed.set()
        return 7

    async def launch(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(
            stdin=FakeStdin(),
            stdout=FakeStdout(['{"type":"thread.started","thread_id":"t"}']),
            stderr=stderr,
            returncode=7,
            wait=wait,
            _transport=SimpleNamespace(get_pipe_transport=lambda fd: pipe if fd == 2 else None),
        )

    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", launch)
    signal = asyncio.Event()
    thread = Codex(codex_path_override="codex").start_thread()
    turn = await thread.run_streamed("hello", TurnOptions(signal=signal))
    async with contextlib.aclosing(turn.events) as events:
        assert (await anext(events)).type == "thread.started"
        pending = asyncio.ensure_future(anext(events))
        try:
            await asyncio.wait_for(exit_observed.wait(), timeout=2)
            assert not pending.done()
            signal.set()
            done, _ = await asyncio.wait({pending}, timeout=2)
            assert pending in done, "Signal did not release inherited stderr"
            with pytest.raises(
                RuntimeError, match="^Codex exec exited with code 7: CLI diagnostic$"
            ):
                await pending
            assert stderr.at_eof()
        finally:
            stderr.feed_eof()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_late_signal_preserves_queued_codex_event(monkeypatch: pytest.MonkeyPatch) -> None:
    # Control the boundary between the reader buffer and bytes still in a paused pipe.
    reader = asyncio.StreamReader()
    reader.feed_data(b'{"type":"thread.started","thread_id":"t"}\n{"type":"turn.')
    closed = asyncio.Event()

    class PausedPipe(asyncio.ReadTransport):
        paused = False

        def is_closing(self) -> bool:
            return closed.is_set()

        def pause_reading(self) -> None:
            self.paused = True

        def resume_reading(self) -> None:
            if self.paused:
                self.paused = False
                asyncio.get_running_loop().call_soon(reader.feed_data, b'started"}\n')

        def close(self) -> None:
            reader.feed_eof()
            closed.set()

    pipe = PausedPipe()

    async def launch(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(
            stdin=FakeStdin(),
            stdout=reader,
            stderr=FakeStderr([]),
            returncode=0,
            wait=_wait,
            _transport=SimpleNamespace(get_pipe_transport=lambda fd: pipe if fd == 1 else None),
        )

    async def _wait() -> int:
        return 0

    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", launch)
    signal = asyncio.Event()
    thread = Codex(codex_path_override="codex").start_thread()
    turn = await thread.run_streamed("hello", TurnOptions(signal=signal))
    async with contextlib.aclosing(turn.events) as events:
        await anext(events)
        signal.set()
        # Model a pending data callback that pauses the transport after the signal fires.
        asyncio.get_running_loop().call_soon(pipe.pause_reading)
        await asyncio.wait_for(closed.wait(), timeout=2)
        assert [event.type async for event in events] == ["turn.started"]


@pytest.mark.asyncio
async def test_codex_exec_run_raises_without_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    process = FakeProcess(stdout_lines=[], stdin_present=False, returncode=None)

    async def fake_create_subprocess_exec(*args: Any, **kwargs: Any) -> FakeProcess:
        return process

    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    exec_client = exec_module.CodexExec(executable_path="/bin/codex")
    args = exec_module.CodexExecArgs(input="hello")

    with pytest.raises(RuntimeError, match="no stdin"):
        async for _ in exec_client.run(args):
            pass
    assert process.killed is True
    assert process.returncode is not None


@pytest.mark.asyncio
async def test_codex_exec_run_raises_without_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    process = FakeProcess(stdout_lines=[], stdout_present=False, returncode=None)

    async def fake_create_subprocess_exec(*args: Any, **kwargs: Any) -> FakeProcess:
        return process

    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    exec_client = exec_module.CodexExec(executable_path="/bin/codex")
    args = exec_module.CodexExecArgs(input="hello")

    with pytest.raises(RuntimeError, match="no stdout"):
        async for _ in exec_client.run(args):
            pass
    assert process.killed is True
    assert process.returncode is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "path"), [("linux", "codex.cmd"), ("win32", "codex.exe")])
async def test_codex_signal_terminates_direct_process(
    monkeypatch: pytest.MonkeyPatch, platform: str, path: str
) -> None:
    signal = asyncio.Event()
    terminated = asyncio.Event()

    class DirectProcess(FakeProcess):
        def terminate(self) -> None:
            self.returncode = 1
            terminated.set()

    process = DirectProcess(
        stdout_lines=['{"type":"thread.started","thread_id":"t"}'], returncode=None
    )

    async def launch(executable: str, *_args: Any, **_kwargs: Any) -> DirectProcess:
        assert executable == path
        return process

    monkeypatch.setattr(exec_module, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", launch)
    turn = (
        await Codex(codex_path_override=path)
        .start_thread()
        .run_streamed("hello", TurnOptions(signal=signal))
    )
    try:
        await anext(turn.events)
        signal.set()
        await asyncio.wait_for(terminated.wait(), timeout=2)
    finally:
        await turn.events.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "nonzero", "timeout"])
async def test_windows_batch_stop_falls_back_to_launcher(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    # Control the OS process boundary so taskkill failures cannot target a real PID.
    stopped = asyncio.Event()
    killer_started = asyncio.Event()
    release_killer = asyncio.Event()
    calls: list[tuple[str, ...]] = []

    class Launcher(FakeProcess):
        pid = 4242

        def kill(self) -> None:
            self.returncode = 1
            stopped.set()

        async def wait(self) -> None:
            await stopped.wait()

    class Killer:
        returncode: int | None = None

        async def wait(self) -> None:
            await release_killer.wait()
            if self.returncode is None:
                self.returncode = 1

        def kill(self) -> None:
            self.returncode = -1
            release_killer.set()

    launcher = Launcher(stdout_lines=['{"type":"thread.started","thread_id":"t"}'], returncode=None)
    killer = Killer()

    async def launch(*args: str, **_kwargs: Any) -> Launcher | Killer:
        if args[0] == "codex.CMD":
            return launcher
        calls.append(args)
        killer_started.set()
        if failure == "missing":
            raise FileNotFoundError
        return killer

    monkeypatch.setattr(exec_module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", launch)
    if failure == "timeout":
        monkeypatch.setattr(exec_module, "_TASKKILL_TIMEOUT_SECONDS", 0.01)
    signal = asyncio.Event()
    turn = (
        await Codex(codex_path_override="codex.CMD")
        .start_thread()
        .run_streamed("hello", TurnOptions(signal=signal))
    )
    await anext(turn.events)
    signal.set()
    close: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(killer_started.wait(), timeout=2)
        close = asyncio.create_task(turn.events.aclose())
        # Let close overlap the in-flight tree stop before releasing taskkill.
        await asyncio.sleep(0)
        if failure == "nonzero":
            assert not stopped.is_set()
            release_killer.set()
        done, _ = await asyncio.wait({close}, timeout=2)
        assert close in done, "Closing the stream did not finish after taskkill failed."
        await close
        assert stopped.is_set()
        assert len(calls) == 1
        assert calls[0][0].endswith(os.path.join("System32", "taskkill.exe"))
        assert calls[0][1:] == ("/PID", "4242", "/T", "/F")
        if failure == "timeout":
            assert killer.returncode == -1
    finally:
        release_killer.set()
        stopped.set()
        if close is not None:
            await asyncio.gather(close, return_exceptions=True)
        await turn.events.aclose()


@pytest.mark.parametrize(
    ("system", "arch", "expected"),
    [
        ("linux", "x86_64", "x86_64-unknown-linux-musl"),
        ("linux", "aarch64", "aarch64-unknown-linux-musl"),
        ("darwin", "x86_64", "x86_64-apple-darwin"),
        ("darwin", "arm64", "aarch64-apple-darwin"),
        ("win32", "x86_64", "x86_64-pc-windows-msvc"),
        ("win32", "arm64", "aarch64-pc-windows-msvc"),
    ],
)
def test_platform_target_triple_mapping(
    monkeypatch: pytest.MonkeyPatch, system: str, arch: str, expected: str
) -> None:
    monkeypatch.setattr(exec_module.sys, "platform", system)
    monkeypatch.setattr(exec_module.platform, "machine", lambda: arch)
    assert exec_module._platform_target_triple() == expected


def test_platform_target_triple_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(exec_module.sys, "platform", "solaris")
    monkeypatch.setattr(exec_module.platform, "machine", lambda: "sparc")
    with pytest.raises(RuntimeError, match="Unsupported platform"):
        exec_module._platform_target_triple()


def test_find_codex_path_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_PATH", "/custom/codex")
    assert exec_module.find_codex_path() == "/custom/codex"


def test_find_codex_path_uses_shutil_which(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEX_PATH", raising=False)
    monkeypatch.setattr(exec_module.shutil, "which", lambda _name: "/usr/local/bin/codex")
    assert exec_module.find_codex_path() == "/usr/local/bin/codex"


def test_find_codex_path_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEX_PATH", raising=False)
    monkeypatch.setattr(exec_module.shutil, "which", lambda _name: None)
    monkeypatch.setattr(exec_module, "_platform_target_triple", lambda: "dummy-triple")
    monkeypatch.setattr(exec_module.sys, "platform", "linux")
    result = exec_module.find_codex_path()
    expected_root = (
        Path(cast(str, exec_module.__file__)).resolve().parent.parent.parent
        / "vendor"
        / "dummy-triple"
        / "codex"
        / "codex"
    )
    assert result == str(expected_root)


@pytest.mark.asyncio
async def test_thread_run_streamed_passes_options_and_updates_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = [
        {"type": "thread.started", "thread_id": "thread-42"},
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1},
        },
    ]
    fake_exec = FakeExec(events)
    options = CodexOptions(base_url="https://example.com", api_key="api-key")
    thread_options = ThreadOptions(
        model="gpt-4.1-mini",
        sandbox_mode="read-only",
        working_directory="/work",
        skip_git_repo_check=True,
        model_reasoning_effort="low",
        network_access_enabled=False,
        web_search_mode="cached",
        approval_policy="on-request",
        additional_directories=["/extra"],
    )
    thread = Thread(
        exec_client=cast(CodexExec, fake_exec),
        options=options,
        thread_options=thread_options,
    )
    cleanup_called = False

    def fake_create_output_schema_file(schema: dict[str, Any] | None) -> OutputSchemaFile:
        nonlocal cleanup_called

        def cleanup() -> None:
            nonlocal cleanup_called
            cleanup_called = True

        return OutputSchemaFile(schema_path="/tmp/schema.json", cleanup=cleanup)

    monkeypatch.setattr(thread_module, "create_output_schema_file", fake_create_output_schema_file)

    streamed = await thread.run_streamed(
        [
            {"type": "text", "text": "hello"},
            {"type": "local_image", "path": "/tmp/a.png"},
        ],
        TurnOptions(output_schema={"type": "object"}),
    )
    collected = [event async for event in streamed.events]

    assert collected[0].type == "thread.started"
    assert thread.id == "thread-42"
    assert cleanup_called is True

    assert fake_exec.last_args is not None
    assert fake_exec.last_args.output_schema_file == "/tmp/schema.json"
    assert fake_exec.last_args.model == "gpt-4.1-mini"
    assert fake_exec.last_args.sandbox_mode == "read-only"
    assert fake_exec.last_args.working_directory == "/work"
    assert fake_exec.last_args.skip_git_repo_check is True
    assert fake_exec.last_args.model_reasoning_effort == "low"
    assert fake_exec.last_args.network_access_enabled is False
    assert fake_exec.last_args.web_search_mode == "cached"
    assert fake_exec.last_args.approval_policy == "on-request"
    assert fake_exec.last_args.additional_directories == ["/extra"]
    assert fake_exec.last_args.images == ["/tmp/a.png"]


@pytest.mark.asyncio
async def test_thread_run_aggregates_items_and_usage() -> None:
    events = [
        {"type": "thread.started", "thread_id": "thread-1"},
        {
            "type": "item.completed",
            "item": {"id": "agent-1", "type": "agent_message", "text": "done"},
        },
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 2, "cached_input_tokens": 1, "output_tokens": 3},
        },
    ]
    thread = Thread(
        exec_client=cast(CodexExec, FakeExec(events)),
        options=CodexOptions(),
        thread_options=ThreadOptions(),
    )
    result = await thread.run("hello")

    assert result.final_response == "done"
    assert result.usage == Usage(
        input_tokens=2,
        cached_input_tokens=1,
        output_tokens=3,
    )
    assert len(result.items) == 1


@pytest.mark.asyncio
async def test_thread_run_raises_on_failure() -> None:
    events = [
        {"type": "turn.failed", "error": {"message": "boom"}},
    ]
    thread = Thread(
        exec_client=cast(CodexExec, FakeExec(events)),
        options=CodexOptions(),
        thread_options=ThreadOptions(),
    )
    with pytest.raises(RuntimeError, match="boom"):
        await thread.run("hello")


@pytest.mark.asyncio
async def test_thread_run_raises_on_stream_error() -> None:
    events = [
        {"type": "error", "message": "boom"},
    ]
    thread = Thread(
        exec_client=cast(CodexExec, FakeExec(events)),
        options=CodexOptions(),
        thread_options=ThreadOptions(),
    )
    with pytest.raises(RuntimeError, match="Codex stream error: boom"):
        await thread.run("hello")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event, error_message",
    [
        ({"type": "turn.failed", "error": {"message": "boom"}}, "boom"),
        ({"type": "error", "message": "boom"}, "Codex stream error: boom"),
        (
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 2, "cached_input_tokens": 1, "output_tokens": 3},
            },
            None,
        ),
    ],
    ids=["turn-failed", "stream-error", "success"],
)
async def test_thread_run_cleans_up_owned_resources(
    monkeypatch: pytest.MonkeyPatch, event: dict[str, Any], error_message: str | None
) -> None:
    # Keep the subprocess live after its event to exercise ownership at Thread.run().
    process = FakeProcess(stdout_lines=[json.dumps(event) + "\n"], returncode=None)
    schema_path: Path | None = None

    async def fake_create_subprocess_exec(*args: Any, **kwargs: Any) -> FakeProcess:
        nonlocal schema_path
        schema_path = Path(args[args.index("--output-schema") + 1])
        assert schema_path.is_file()
        return process

    monkeypatch.setattr(exec_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    thread = Thread(
        exec_client=CodexExec(executable_path="/bin/codex"),
        options=CodexOptions(),
        thread_options=ThreadOptions(),
    )
    options = TurnOptions(output_schema={"type": "object"})
    generator = thread._run_streamed_internal("hello", options)
    # Retain the owned iterator so garbage collection cannot stand in for explicit cleanup.
    monkeypatch.setattr(thread, "_run_streamed_internal", lambda *args: generator)

    try:
        if error_message is not None:
            with pytest.raises(RuntimeError, match=error_message):
                await thread.run("hello", options)
        else:
            result = await thread.run("hello", options)
            assert result.usage == Usage(input_tokens=2, cached_input_tokens=1, output_tokens=3)

        assert process.killed is (error_message is not None)
        assert process.returncode == 0
        assert schema_path is not None
        assert not schema_path.exists()
    finally:
        await generator.aclose()


@pytest.mark.asyncio
async def test_thread_run_streamed_raises_on_parse_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = ["not-json"]
    fake_exec = FakeExec(events)
    thread = Thread(
        exec_client=cast(CodexExec, fake_exec),
        options=CodexOptions(),
        thread_options=ThreadOptions(),
    )

    def fake_create_output_schema_file(schema: dict[str, Any] | None) -> OutputSchemaFile:
        return OutputSchemaFile(schema_path=None, cleanup=lambda: None)

    monkeypatch.setattr(thread_module, "create_output_schema_file", fake_create_output_schema_file)

    streamed = await thread.run_streamed("hello")
    with pytest.raises(RuntimeError, match="Failed to parse event"):
        async for _ in streamed.events:
            pass


@pytest.mark.asyncio
async def test_thread_run_streamed_idle_timeout_sets_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = [
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1},
        }
    ]
    fake_exec = FakeExec(events, delay=0.2)
    thread = Thread(
        exec_client=cast(CodexExec, fake_exec),
        options=CodexOptions(),
        thread_options=ThreadOptions(),
    )
    signal = asyncio.Event()

    def fake_create_output_schema_file(schema: dict[str, Any] | None) -> OutputSchemaFile:
        return OutputSchemaFile(schema_path=None, cleanup=lambda: None)

    monkeypatch.setattr(thread_module, "create_output_schema_file", fake_create_output_schema_file)

    with pytest.raises(RuntimeError, match="Codex stream idle for"):
        async for _ in thread._run_streamed_internal(
            "hello", TurnOptions(signal=signal, idle_timeout_seconds=0.01)
        ):
            pass

    assert signal.is_set() is True


@pytest.mark.asyncio
async def test_thread_run_streamed_idle_timeout_creates_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = [
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1},
        }
    ]
    fake_exec = FakeExec(events, delay=0.2)
    thread = Thread(
        exec_client=cast(CodexExec, fake_exec),
        options=CodexOptions(),
        thread_options=ThreadOptions(),
    )

    def fake_create_output_schema_file(schema: dict[str, Any] | None) -> OutputSchemaFile:
        return OutputSchemaFile(schema_path=None, cleanup=lambda: None)

    monkeypatch.setattr(thread_module, "create_output_schema_file", fake_create_output_schema_file)

    with pytest.raises(RuntimeError, match="Codex stream idle for"):
        async for _ in thread._run_streamed_internal(
            "hello", TurnOptions(idle_timeout_seconds=0.01)
        ):
            pass

    assert fake_exec.last_args is not None
    assert fake_exec.last_args.signal is not None
    assert fake_exec.last_args.signal.is_set() is True
